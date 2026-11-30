"""Pluggable KeyProvider (File / Env / PKCS#11 HSM) and Vault encryption-at-rest engine."""
import abc
import base64
import hashlib
import json
import logging
import os
import pickle
import threading
import typing as t

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_LOGGER = logging.getLogger('dm.security')

_FALLBACK_PROCESS_SEED = b"dimensigon-default-vault-kek-v3.1"
_AAD_CONTEXT = b"dimensigon-vault-v1"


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

        # Use the Dimension RSA private key cached on the Flask app (or read via a
        # separate raw engine connection so we NEVER touch db.session inside flush!).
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
        self.token_label = token_label or os.environ.get("DM_PKCS11_TOKEN_LABEL") or os.environ.get("DM_PKCS11_TOKEN", "dimensigon")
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


_provider_lock = threading.Lock()
_cached_provider: t.Optional[KeyProvider] = None


def reset_key_provider_cache() -> None:
    global _cached_provider
    with _provider_lock:
        _cached_provider = None


def get_key_provider(force_reload: bool = False) -> KeyProvider:
    global _cached_provider
    if _cached_provider is not None and not force_reload:
        return _cached_provider
    with _provider_lock:
        kind = os.environ.get("DM_KEY_PROVIDER", "").strip().lower()
        if not kind:
            if os.environ.get("DM_VAULT_MASTER_KEY") or os.environ.get("DM_KEK_SECRET"):
                kind = "env"
            elif os.environ.get("DM_PKCS11_MODULE"):
                kind = "pkcs11"
            else:
                kind = "file"
        if kind == "env":
            provider = EnvKeyProvider()
        elif kind == "pkcs11":
            provider = PKCS11KeyProvider()
        elif kind == "file":
            provider = FileKeyProvider()
        else:
            raise ValueError(f"Unsupported DM_KEY_PROVIDER '{kind}' (expected file, env, or pkcs11)")
        if not force_reload:
            _cached_provider = provider
        return provider


def _get_raw_dek() -> bytes:
    # Re-evaluate FileKeyProvider dynamically per app context so distinct test apps
    # or Dimensions derive their respective keys cleanly.
    if os.environ.get("DM_KEY_PROVIDER", "").strip().lower() in ("env", "pkcs11") or \
       os.environ.get("DM_VAULT_MASTER_KEY") or os.environ.get("DM_KEK_SECRET") or os.environ.get("DM_PKCS11_MODULE"):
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
    chosen = (cipher or os.environ.get("DM_VAULT_CIPHER", "fernet")).strip().lower()

    if chosen == "aes256gcm":
        nonce = os.urandom(12)
        ct = AESGCM(raw_dek).encrypt(nonce, payload, _AAD_CONTEXT)
        return "AESGCM:v1:" + base64.urlsafe_b64encode(nonce + ct).decode("ascii")

    fernet_key = base64.urlsafe_b64encode(raw_dek)
    token = Fernet(fernet_key).encrypt(payload).decode("ascii")
    return "FERNET:v1:" + token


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
        if stored.startswith("FERNET:v1:"):
            token = stored[len("FERNET:v1:"):].encode("ascii")
            fernet_key = base64.urlsafe_b64encode(raw_dek)
            plaintext = Fernet(fernet_key).decrypt(token)
            return json.loads(plaintext.decode("utf-8"))
        if stored.startswith("AESGCM:v1:"):
            blob = base64.urlsafe_b64decode(stored[len("AESGCM:v1:"):].encode("ascii"))
            nonce, ct = blob[:12], blob[12:]
            plaintext = AESGCM(raw_dek).decrypt(nonce, ct, _AAD_CONTEXT)
            return json.loads(plaintext.decode("utf-8"))
        # Fallback if plain JSON text was stored during a manual migration
        try:
            return json.loads(stored)
        except Exception:
            return stored

    return stored
