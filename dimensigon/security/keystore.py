"""Pluggable KeyProvider (File / Env / PKCS#11 HSM / AWS KMS / GCP KMS / Azure Key Vault)
and Post-Quantum safe AES-256-GCM Vault encryption-at-rest engine."""
import abc
import base64
import hashlib
import json
import logging
import os
import pickle
import threading
import time
import typing as t

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_LOGGER = logging.getLogger('dm.security')

_FALLBACK_PROCESS_SEED = b"dimensigon-default-vault-kek-v3.1"
_AAD_CONTEXT = b"dimensigon-vault-v1"
DEFAULT_VAULT_CIPHER = "aes256gcm"


class KeyProvider(abc.ABC):
    """Abstract Key Encryption Key (KEK) provider."""

    name: str = "base"

    @abc.abstractmethod
    def derive_kek(self, context: bytes = b"vault-dek") -> bytes:
        """Return a 32-byte Key Encryption Key for the given domain context."""

    def wrap_key(self, dek: bytes) -> bytes:
        """Wrap a 32-byte Data Encryption Key using AES-256-GCM under this provider's KEK."""
        kek = self.derive_kek(b"key-wrap")
        nonce = os.urandom(12)
        return nonce + AESGCM(kek).encrypt(nonce, dek, b"dm-dek-wrap")

    def unwrap_key(self, wrapped_dek: bytes) -> bytes:
        """Unwrap a previously wrapped Data Encryption Key."""
        kek = self.derive_kek(b"key-wrap")
        nonce, ct = wrapped_dek[:12], wrapped_dek[12:]
        return AESGCM(kek).decrypt(nonce, ct, b"dm-dek-wrap")


class EnvKeyProvider(KeyProvider):
    """Derives KEK from DM_VAULT_MASTER_KEY / DM_KEK_SECRET environment secret."""

    name = "env"

    def __init__(self, secret: t.Optional[str] = None):
        raw = secret or os.environ.get("DM_VAULT_MASTER_KEY") or os.environ.get("DM_KEK_SECRET")
        if not raw:
            raise ValueError("EnvKeyProvider requires DM_VAULT_MASTER_KEY or DM_KEK_SECRET to be set")
        self._secret = raw.encode("utf-8") if isinstance(raw, str) else raw

    def derive_kek(self, context: bytes = b"vault-dek") -> bytes:
        return HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=b"dimensigon-env-kek-v1",
            info=context,
        ).derive(self._secret)


class FileKeyProvider(KeyProvider):
    """Derives KEK from a local keyfile or the Dimension RSA private key (zero-config mesh sync)."""

    name = "file"

    def __init__(self, key_file: t.Optional[str] = None):
        self._key_file = key_file or os.environ.get("DM_KEK_FILE")

    def _seed_material(self) -> bytes:
        if self._key_file and os.path.exists(self._key_file):
            with open(self._key_file, "rb") as fh:
                data = fh.read().strip()
                if data:
                    return data

        # Use the Dimension RSA private key cached on the Flask app so we never touch
        # db.session inside SQLAlchemy flush.
        try:
            from flask import has_app_context, current_app
            if has_app_context():
                app = current_app._get_current_object()
                cached_seed = getattr(app, "_cached_vault_seed", None)
                if cached_seed is not None:
                    return cached_seed

                from dimensigon.domain.entities import dimension as dim_mod
                dim = dim_mod.current.get(app)
                if dim is not None and getattr(dim, "private", None) is not None:
                    seed = dim.private.save_pkcs1()
                    app._cached_vault_seed = seed
                    return seed

                sk = app.config.get("SECRET_KEY")
                if sk:
                    seed = sk.encode("utf-8") if isinstance(sk, str) else sk
                    app._cached_vault_seed = seed
                    return seed
        except Exception:
            pass

        env_sk = os.environ.get("DM_SECRET_KEY")
        if env_sk:
            return env_sk.encode("utf-8")
        return _FALLBACK_PROCESS_SEED

    def derive_kek(self, context: bytes = b"vault-dek") -> bytes:
        return HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=b"dimensigon-file-kek-v1",
            info=context,
        ).derive(self._seed_material())


class PKCS11KeyProvider(KeyProvider):
    """Hardware Security Module (HSM / SoftHSMv2) provider via PKCS#11."""

    name = "pkcs11"

    def __init__(self, module_path: t.Optional[str] = None, token_label: t.Optional[str] = None,
                 user_pin: t.Optional[str] = None, key_label: t.Optional[str] = None):
        self.module_path = module_path or os.environ.get("DM_PKCS11_MODULE") or os.environ.get("DM_PKCS11_LIB")
        self.token_label = (
            token_label
            or os.environ.get("DM_PKCS11_TOKEN_LABEL")
            or os.environ.get("DM_PKCS11_TOKEN", "dimensigon")
        )
        self.user_pin = user_pin or os.environ.get("DM_PKCS11_PIN", "")
        self.key_label = key_label or os.environ.get("DM_PKCS11_KEY_LABEL", "dm-vault-kek")
        if not self.module_path:
            raise ValueError("PKCS11KeyProvider requires DM_PKCS11_MODULE path to PKCS#11 shared library")

    def _open_session(self):
        try:
            import pkcs11
        except ImportError as exc:
            raise RuntimeError(
                "python-pkcs11 is required for DM_KEY_PROVIDER=pkcs11 (pip install python-pkcs11)"
            ) from exc
        lib = pkcs11.lib(self.module_path)
        token = lib.get_token(token_label=self.token_label)
        return token.open(user_pin=self.user_pin, rw=True), pkcs11

    def derive_kek(self, context: bytes = b"vault-dek") -> bytes:
        session, pkcs11 = self._open_session()
        with session:
            try:
                key = session.get_key(object_class=pkcs11.ObjectClass.SECRET_KEY, label=self.key_label)
            except Exception:
                key = session.generate_key(
                    pkcs11.KeyType.GENERIC_SECRET, 256,
                    label=self.key_label, store=True,
                    capabilities=pkcs11.MechanismFlag.SIGN,
                )
            sig = bytes(key.sign(b"dimensigon-pkcs11-kdf:" + context, mechanism=pkcs11.Mechanism.SHA256_HMAC))
            return hashlib.sha256(sig).digest()


class _CloudEnvelopeKeyProvider(KeyProvider):
    """Base envelope-encryption provider for Cloud KMS services (AWS KMS, GCP KMS, Azure Key Vault).

    Generates or loads a 256-bit Data Encryption Key wrapped by the remote Cloud KMS master key
    (stored as ciphertext in ``DM_KMS_WRAPPED_DEK`` or ``0600`` ``DM_KMS_DEK_FILE``) and caches the
    unwrapped key in process memory for ``DM_KMS_CACHE_TTL`` seconds (default 3600s).
    """

    def __init__(self, dek_file: t.Optional[str] = None, wrapped_dek: t.Optional[str] = None,
                 cache_ttl: t.Optional[float] = None):
        self._explicit_dek_file = dek_file
        self._explicit_wrapped_dek = wrapped_dek
        self.cache_ttl = (
            float(cache_ttl)
            if cache_ttl is not None
            else float(os.environ.get("DM_KMS_CACHE_TTL", "3600"))
        )
        self._dek_lock = threading.Lock()
        self._cached_seed: t.Optional[bytes] = None
        self._cache_expires: float = 0.0

    @abc.abstractmethod
    def _kms_wrap(self, plaintext: bytes) -> bytes:
        """Encrypt/wrap 32-byte key material using the remote Cloud KMS key."""

    @abc.abstractmethod
    def _kms_unwrap(self, ciphertext: bytes) -> bytes:
        """Decrypt/unwrap ciphertext bytes using the remote Cloud KMS key."""

    def _kms_generate_data_key(self) -> t.Tuple[bytes, bytes]:
        raw = os.urandom(32)
        return raw, self._kms_wrap(raw)

    def _resolve_dek_file(self) -> str:
        if self._explicit_dek_file:
            return self._explicit_dek_file
        env_path = os.environ.get("DM_KMS_DEK_FILE")
        if env_path:
            return env_path
        try:
            from flask import has_app_context, current_app
            if has_app_context() and getattr(current_app, "dm", None):
                cfg_dir = getattr(current_app.dm.config, "config_dir", None)
                if cfg_dir:
                    return os.path.join(cfg_dir, f".vault.{self.name}.dek")
        except Exception:
            pass
        base_dir = os.path.expanduser("~/.dimensigon")
        os.makedirs(base_dir, exist_ok=True)
        return os.path.join(base_dir, f".vault.{self.name}.dek")

    @staticmethod
    def _write_mode_0600(path: str, data: bytes) -> None:
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{path}.tmp.{os.getpid()}"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        os.replace(tmp_path, path)

    def _get_unwrapped_seed(self) -> bytes:
        now = time.monotonic()
        if self._cached_seed is not None and now < self._cache_expires:
            return self._cached_seed

        with self._dek_lock:
            now = time.monotonic()
            if self._cached_seed is not None and now < self._cache_expires:
                return self._cached_seed

            wrapped_b64 = self._explicit_wrapped_dek or os.environ.get("DM_KMS_WRAPPED_DEK")
            if wrapped_b64:
                ct = base64.b64decode(wrapped_b64.strip())
                seed = bytes(self._kms_unwrap(ct))
            else:
                dek_path = self._resolve_dek_file()
                if os.path.exists(dek_path) and os.path.getsize(dek_path) > 0:
                    with open(dek_path, "rb") as fh:
                        ct = base64.b64decode(fh.read().strip())
                    seed = bytes(self._kms_unwrap(ct))
                else:
                    raw, ct = self._kms_generate_data_key()
                    self._write_mode_0600(dek_path, base64.b64encode(ct))
                    seed = bytes(raw)

            if len(seed) != 32:
                seed = hashlib.sha256(seed).digest()
            self._cached_seed = seed
            self._cache_expires = now + max(0.0, self.cache_ttl)
            return seed

    def wrap_key(self, dek: bytes) -> bytes:
        return self._kms_wrap(dek)

    def unwrap_key(self, wrapped_dek: bytes) -> bytes:
        return self._kms_unwrap(wrapped_dek)

    def derive_kek(self, context: bytes = b"vault-dek") -> bytes:
        return HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=b"dimensigon-kms-kek-v1",
            info=context,
        ).derive(self._get_unwrapped_seed())


class AWSKMSKeyProvider(_CloudEnvelopeKeyProvider):
    """AWS Key Management Service (KMS) envelope KeyProvider."""

    name = "aws-kms"

    def __init__(self, key_id: t.Optional[str] = None, region_name: t.Optional[str] = None,
                 endpoint_url: t.Optional[str] = None, encryption_context: t.Optional[t.Dict[str, str]] = None,
                 **kwargs):
        super().__init__(**kwargs)
        self.key_id = key_id or os.environ.get("DM_AWS_KMS_KEY_ID")
        if not self.key_id:
            raise ValueError("AWSKMSKeyProvider requires DM_AWS_KMS_KEY_ID (KMS Key ID, ARN, or Alias ARN)")
        self.region_name = (
            region_name
            or os.environ.get("DM_AWS_REGION")
            or os.environ.get("AWS_REGION")
            or os.environ.get("AWS_DEFAULT_REGION")
        )
        self.endpoint_url = endpoint_url or os.environ.get("DM_AWS_KMS_ENDPOINT_URL")
        ctx = {"service": "dimensigon-vault"}
        env_ctx = os.environ.get("DM_AWS_KMS_CONTEXT")
        if env_ctx:
            ctx.update(json.loads(env_ctx))
        if encryption_context:
            ctx.update(encryption_context)
        self.encryption_context = ctx

    def _client(self):
        try:
            import boto3
        except ImportError as exc:
            raise RuntimeError(
                "boto3 is required for DM_KEY_PROVIDER=aws-kms (pip install boto3)"
            ) from exc
        client_kwargs: t.Dict[str, t.Any] = {}
        if self.region_name:
            client_kwargs["region_name"] = self.region_name
        if self.endpoint_url:
            client_kwargs["endpoint_url"] = self.endpoint_url
        return boto3.client("kms", **client_kwargs)

    def _kms_generate_data_key(self) -> t.Tuple[bytes, bytes]:
        client = self._client()
        if hasattr(client, "generate_data_key"):
            try:
                resp = client.generate_data_key(
                    KeyId=self.key_id,
                    KeySpec="AES_256",
                    EncryptionContext=self.encryption_context,
                )
                return bytes(resp["Plaintext"]), bytes(resp["CiphertextBlob"])
            except Exception:
                pass
        return super()._kms_generate_data_key()

    def _kms_wrap(self, plaintext: bytes) -> bytes:
        resp = self._client().encrypt(
            KeyId=self.key_id,
            Plaintext=plaintext,
            EncryptionContext=self.encryption_context,
        )
        return bytes(resp["CiphertextBlob"])

    def _kms_unwrap(self, ciphertext: bytes) -> bytes:
        resp = self._client().decrypt(
            CiphertextBlob=ciphertext,
            KeyId=self.key_id,
            EncryptionContext=self.encryption_context,
        )
        return bytes(resp["Plaintext"])


class GCPKMSKeyProvider(_CloudEnvelopeKeyProvider):
    """Google Cloud KMS envelope KeyProvider."""

    name = "gcp-kms"

    def __init__(self, key_name: t.Optional[str] = None, aad: t.Optional[bytes] = None, **kwargs):
        super().__init__(**kwargs)
        self.key_name = key_name or os.environ.get("DM_GCP_KMS_KEY_NAME")
        if not self.key_name:
            raise ValueError(
                "GCPKMSKeyProvider requires DM_GCP_KMS_KEY_NAME "
                "(projects/{p}/locations/{l}/keyRings/{kr}/cryptoKeys/{k})"
            )
        env_aad = os.environ.get("DM_GCP_KMS_AAD")
        self.aad = aad if aad is not None else (env_aad.encode("utf-8") if env_aad else _AAD_CONTEXT)

    @staticmethod
    def _client():
        try:
            from google.cloud import kms as gcp_kms
        except ImportError as exc:
            raise RuntimeError(
                "google-cloud-kms is required for DM_KEY_PROVIDER=gcp-kms (pip install google-cloud-kms)"
            ) from exc
        return gcp_kms.KeyManagementServiceClient()

    def _kms_wrap(self, plaintext: bytes) -> bytes:
        resp = self._client().encrypt(
            request={
                "name": self.key_name,
                "plaintext": plaintext,
                "additional_authenticated_data": self.aad,
            }
        )
        return bytes(resp.ciphertext)

    def _kms_unwrap(self, ciphertext: bytes) -> bytes:
        resp = self._client().decrypt(
            request={
                "name": self.key_name,
                "ciphertext": ciphertext,
                "additional_authenticated_data": self.aad,
            }
        )
        return bytes(resp.plaintext)


class AzureKeyVaultKeyProvider(_CloudEnvelopeKeyProvider):
    """Azure Key Vault CryptographyClient envelope KeyProvider."""

    name = "azure-kv"

    def __init__(self, key_id: t.Optional[str] = None, vault_url: t.Optional[str] = None,
                 key_name: t.Optional[str] = None, algorithm: t.Optional[str] = None, **kwargs):
        super().__init__(**kwargs)
        resolved_key_id = key_id or os.environ.get("DM_AZURE_KV_KEY_ID")
        if not resolved_key_id:
            v_url = (vault_url or os.environ.get("DM_AZURE_KV_URL", "")).rstrip("/")
            k_name = key_name or os.environ.get("DM_AZURE_KV_KEY_NAME", "")
            if v_url and k_name:
                resolved_key_id = f"{v_url}/keys/{k_name}"
        if not resolved_key_id:
            raise ValueError(
                "AzureKeyVaultKeyProvider requires DM_AZURE_KV_KEY_ID "
                "(or DM_AZURE_KV_URL + DM_AZURE_KV_KEY_NAME)"
            )
        self.key_id = resolved_key_id
        self.algorithm = algorithm or os.environ.get("DM_AZURE_KV_ALGORITHM", "RSA-OAEP-256")

    def _crypto_client(self):
        try:
            from azure.identity import DefaultAzureCredential
            from azure.keyvault.keys.crypto import CryptographyClient
        except ImportError as exc:
            raise RuntimeError(
                "azure-identity and azure-keyvault-keys are required for DM_KEY_PROVIDER=azure-kv "
                "(pip install azure-identity azure-keyvault-keys)"
            ) from exc
        credential = DefaultAzureCredential()
        return CryptographyClient(self.key_id, credential=credential)

    def _kms_wrap(self, plaintext: bytes) -> bytes:
        res = self._crypto_client().wrap_key(self.algorithm, plaintext)
        return bytes(res.encrypted_key)

    def _kms_unwrap(self, ciphertext: bytes) -> bytes:
        res = self._crypto_client().unwrap_key(self.algorithm, ciphertext)
        return bytes(res.key)


_PROVIDER_ALIASES = {
    "file": "file",
    "env": "env",
    "pkcs11": "pkcs11",
    "hsm": "pkcs11",
    "aws": "aws-kms",
    "awskms": "aws-kms",
    "aws-kms": "aws-kms",
    "aws_kms": "aws-kms",
    "gcp": "gcp-kms",
    "gcpkms": "gcp-kms",
    "gcp-kms": "gcp-kms",
    "gcp_kms": "gcp-kms",
    "azure": "azure-kv",
    "azurekv": "azure-kv",
    "azure-kv": "azure-kv",
    "azure_kv": "azure-kv",
}

_provider_lock = threading.Lock()
_cached_provider: t.Optional[KeyProvider] = None


def reset_key_provider_cache() -> None:
    global _cached_provider
    with _provider_lock:
        _cached_provider = None


def _detect_provider_kind() -> str:
    raw = os.environ.get("DM_KEY_PROVIDER", "").strip().lower()
    if raw:
        canonical = _PROVIDER_ALIASES.get(raw)
        if not canonical:
            raise ValueError(
                f"Unsupported DM_KEY_PROVIDER '{raw}' "
                "(expected file, env, pkcs11, aws-kms, gcp-kms, or azure-kv)"
            )
        return canonical
    if os.environ.get("DM_VAULT_MASTER_KEY") or os.environ.get("DM_KEK_SECRET"):
        return "env"
    if os.environ.get("DM_AWS_KMS_KEY_ID"):
        return "aws-kms"
    if os.environ.get("DM_GCP_KMS_KEY_NAME"):
        return "gcp-kms"
    if os.environ.get("DM_AZURE_KV_KEY_ID") or (
        os.environ.get("DM_AZURE_KV_URL") and os.environ.get("DM_AZURE_KV_KEY_NAME")
    ):
        return "azure-kv"
    if os.environ.get("DM_PKCS11_MODULE") or os.environ.get("DM_PKCS11_LIB"):
        return "pkcs11"
    return "file"


def get_key_provider(force_reload: bool = False) -> KeyProvider:
    global _cached_provider
    if _cached_provider is not None and not force_reload:
        return _cached_provider
    with _provider_lock:
        if _cached_provider is not None and not force_reload:
            return _cached_provider
        kind = _detect_provider_kind()
        if kind == "env":
            provider: KeyProvider = EnvKeyProvider()
        elif kind == "pkcs11":
            provider = PKCS11KeyProvider()
        elif kind == "aws-kms":
            provider = AWSKMSKeyProvider()
        elif kind == "gcp-kms":
            provider = GCPKMSKeyProvider()
        elif kind == "azure-kv":
            provider = AzureKeyVaultKeyProvider()
        else:
            provider = FileKeyProvider()
        if not force_reload:
            _cached_provider = provider
        return provider


def _get_raw_dek() -> bytes:
    # Re-evaluate FileKeyProvider dynamically per app context so distinct test apps
    # or Dimensions derive their respective keys cleanly; use cached provider for
    # explicit external/HSM/Cloud KMS backends.
    if _detect_provider_kind() != "file":
        provider = get_key_provider()
    else:
        provider = FileKeyProvider()
    return provider.derive_kek(b"vault-at-rest-dek-v1")


def encrypt_vault_value(value: t.Any, cipher: t.Optional[str] = None) -> t.Optional[str]:
    if value is None:
        return None
    if isinstance(value, str) and value.startswith(("FERNET:v1:", "AESGCM:v1:")):
        return value

    payload = json.dumps(value, separators=(",", ":")).encode("utf-8")
    raw_dek = _get_raw_dek()
    chosen = (cipher or os.environ.get("DM_VAULT_CIPHER", DEFAULT_VAULT_CIPHER)).strip().lower()

    if chosen == "fernet":
        fernet_key = base64.urlsafe_b64encode(raw_dek)
        token = Fernet(fernet_key).encrypt(payload).decode("ascii")
        return "FERNET:v1:" + token

    nonce = os.urandom(12)
    ct = AESGCM(raw_dek).encrypt(nonce, payload, _AAD_CONTEXT)
    return "AESGCM:v1:" + base64.urlsafe_b64encode(nonce + ct).decode("ascii")


def decrypt_vault_value(stored: t.Any) -> t.Any:
    if stored is None:
        return None

    # Transparent read compatibility for legacy pre-3.1 PickleType BLOB rows
    if isinstance(stored, (bytes, bytearray, memoryview)):
        raw_bytes = bytes(stored)
        try:
            as_text = raw_bytes.decode("utf-8")
            if as_text.startswith(("FERNET:v1:", "AESGCM:v1:")):
                return decrypt_vault_value(as_text)
        except UnicodeDecodeError:
            pass
        return pickle.loads(raw_bytes)

    if isinstance(stored, str):
        raw_dek = _get_raw_dek()
        if stored.startswith("AESGCM:v1:"):
            blob = base64.urlsafe_b64decode(stored[len("AESGCM:v1:"):].encode("ascii"))
            nonce, ct = blob[:12], blob[12:]
            plaintext = AESGCM(raw_dek).decrypt(nonce, ct, _AAD_CONTEXT)
            return json.loads(plaintext.decode("utf-8"))
        if stored.startswith("FERNET:v1:"):
            token = stored[len("FERNET:v1:"):].encode("ascii")
            fernet_key = base64.urlsafe_b64encode(raw_dek)
            plaintext = Fernet(fernet_key).decrypt(token)
            return json.loads(plaintext.decode("utf-8"))
        # Fallback if plain JSON text was stored during a manual migration
        try:
            return json.loads(stored)
        except Exception:
            return stored

    return stored
