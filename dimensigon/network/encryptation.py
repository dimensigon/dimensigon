import base64
import copy
import json
import os
import pickle
import typing as t

import rsa
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding as _asym_padding

from dimensigon.domain.entities import Server
from dimensigon.utils.helpers import encrypt, decrypt
from .exceptions import NotValidMessage

_PUB_KEY_CACHE: dict = {}
_PRIV_KEY_CACHE: dict = {}


def _to_crypto_pub(pub_key: rsa.PublicKey):
    cache_id = (pub_key.n, pub_key.e)
    cached = _PUB_KEY_CACHE.get(cache_id)
    if cached is None:
        cached = serialization.load_pem_public_key(pub_key.save_pkcs1())
        if len(_PUB_KEY_CACHE) > 256:
            _PUB_KEY_CACHE.clear()
        _PUB_KEY_CACHE[cache_id] = cached
    return cached


def _to_crypto_priv(priv_key: rsa.PrivateKey):
    cache_id = (priv_key.n, priv_key.d)
    cached = _PRIV_KEY_CACHE.get(cache_id)
    if cached is None:
        cached = serialization.load_pem_private_key(priv_key.save_pkcs1(), password=None)
        if len(_PRIV_KEY_CACHE) > 256:
            _PRIV_KEY_CACHE.clear()
        _PRIV_KEY_CACHE[cache_id] = cached
    return cached


def _fast_rsa_encrypt(plaintext: bytes, pub_key: rsa.PublicKey) -> bytes:
    if getattr(pub_key, 'n', 0).bit_length() >= 1024 and isinstance(pub_key, rsa.PublicKey):
        return _to_crypto_pub(pub_key).encrypt(plaintext, _asym_padding.PKCS1v15())
    return rsa.encrypt(plaintext, pub_key)


def _fast_rsa_decrypt(ciphertext: bytes, priv_key: rsa.PrivateKey) -> bytes:
    if getattr(priv_key, 'n', 0).bit_length() >= 1024 and isinstance(priv_key, rsa.PrivateKey):
        try:
            return _to_crypto_priv(priv_key).decrypt(ciphertext, _asym_padding.PKCS1v15())
        except ValueError as exc:
            raise rsa.pkcs1.DecryptionError("Decryption failed") from exc
    return rsa.decrypt(ciphertext, priv_key=priv_key)


def _fast_rsa_sign(message: bytes, priv_key: rsa.PrivateKey) -> bytes:
    if getattr(priv_key, 'n', 0).bit_length() >= 1024 and isinstance(priv_key, rsa.PrivateKey):
        return _to_crypto_priv(priv_key).sign(message, _asym_padding.PKCS1v15(), hashes.SHA512())
    return rsa.sign(message, priv_key, 'SHA-512')


def _fast_rsa_verify(message: bytes, signature: bytes, pub_key: rsa.PublicKey) -> None:
    if getattr(pub_key, 'n', 0).bit_length() >= 1024 and isinstance(pub_key, rsa.PublicKey):
        try:
            _to_crypto_pub(pub_key).verify(signature, message, _asym_padding.PKCS1v15(), hashes.SHA512())
            return
        except InvalidSignature:
            # Fall back once in case legacy caller signed with a non-SHA512 digest
            try:
                rsa.verify(message, signature, pub_key)
                return
            except rsa.pkcs1.VerificationError:
                raise
    rsa.verify(message, signature, pub_key)

if t.TYPE_CHECKING:
    pass

"""
Singleton class that allows communication between servers. create a routes dict like follows:

--------
Create all servers
>>>s1 = Server(name='Server1', ip='127.0.0.1', port=5001, route=[], id=uuid.UUID('12345678-1234-5678-1234-567812345678'))
>>>s2 = Server(name='Server2', ip='127.0.0.1', port=5002, route=[], id=uuid.UUID('22345678-1234-5678-1234-567812345678'))
>>>s3 = Server(name='Server3', ip='127.0.0.1', port=5003, route=[s2], id=uuid.UUID('32345678-1234-5678-1234-567812345678'))
>>>s4 = Server(name='Server4', ip='127.0.0.1', port=5004, route=[s2, s3], id=uuid.UUID('42345678-1234-5678-1234-567812345678'))
Create dict like servers
>>>dict_route = {s1.id: s1, s2.id: s2, s3.id: s3, s4.id: s4}
>>>g = Gateway(routes=dict_route)
"""


def pack_msg(data,
             destination: t.Union[Server, str] = None,
             source: t.Union[Server, str] = None,
             pub_key: rsa.PublicKey = None,
             priv_key: rsa.PrivateKey = None,
             cipher_key: bytes = None,
             symmetric_key: bytes = None,
             add_key=False) -> t.Dict[str, t.Any]:
    """
    formats data in a well known encrypted structure. See Return.

    Parameters
    ----------
    destination
    source
    pub_key:
        public key object rsa.PublicKey. Used for encrypting the symmetric key
    priv_key:
        private key object rsa.PrivateKey. Private key must be provided for signing structure and when cipher_key
        provided. If not, no signature will be added.
    cipher_key:
        encrypted symmetric key used for data encryption. If set, symmetric_key must be None
    symmetric_key:
        symmetric key to be used for data encryption. If None, randomly generated from cryptography.fernet.Fernet.generate_key()
    data:
        data to encrypt. Data is pickled and then encoded

    Returns
    -------
    returns a dict with the following structure:
        { "destination": "UUID",
          "source": "UUID",
          "enveloped_data": "encrypted_data",
          "key": "encrypted symmetric key",
          "signature": "current data signature"
        }

    if no priv_key specified it does not encrypt the data. 'key' and 'signature' will not append to the structure.
    if symmetric_key or cipher_key given, 'key' will not append to the structure
    """
    # Security: Always try JSON first (safe serialization)
    # Only use pickle as fallback for non-JSON-serializable objects
    try:
        dumped_data: bytes = json.dumps(data).encode('utf-8')
    except (TypeError, ValueError):
        # WARNING: Using pickle for non-JSON-serializable data
        # Consider making objects JSON-serializable to improve security
        import logging
        logging.getLogger(__name__).warning(
            f"Using pickle serialization for {type(data).__name__}. "
            "Consider implementing JSON serialization for better security."
        )
        dumped_data: bytes = pickle.dumps(data)

    # get symmetric_key
    if cipher_key:
        if not priv_key:
            raise ValueError('priv_key must be provided to decrypt cipher_key')
        else:
            symmetric_key = _fast_rsa_decrypt(cipher_key, priv_key=priv_key)

    # encrypt data
    if pub_key or symmetric_key:
        encrypted_data, new_symmetric_key = encrypt(
            dumped_data,
            symmetric_key=symmetric_key)
    else:
        encrypted_data, new_symmetric_key = dumped_data, None

    msg = dict(enveloped_data=base64.b64encode(encrypted_data).decode('ascii'))

    if destination:
        # warnings.warn("The 'destination' parameter is deprecated, "
        #               "use 'D-Destination header' instead", DeprecationWarning, 2)
        msg.update(destination=str(destination.id) if isinstance(destination, Server) else destination)
    if source:
        msg.update(source=str(source.id) if isinstance(source, Server) else source)
    if pub_key and (new_symmetric_key or add_key):
        msg.update(key=base64.b64encode(_fast_rsa_encrypt(new_symmetric_key or symmetric_key, pub_key)).decode('ascii'))
    if priv_key:
        signature = _fast_rsa_sign(json.dumps(msg, sort_keys=True).encode('ascii'), priv_key)
        msg.update(signature=base64.b64encode(signature).decode('ascii'))
    return msg


def unpack_msg(msg, pub_key: rsa.PublicKey = None, priv_key: rsa.PrivateKey = None, symmetric_key=None,
               cipher_key=None):
    """
    Unpacks msg. If signature in msg, pub_key must be provided to validate it.  Pub_key must be provided to decrypt
    cipher_key if provided.

    Parameters
    ----------
    msg:
        message to be unpacked
    pub_key:
        public key which will be used for signature validation
    priv_key:
        pivate key used for decrypt the cipher_key
    cipher_key:
        encrypted symmetric key used for data encryption. When None checks in the msg if 'key' specified. If Not, then
        symmetric_key may be used.
    symmetric_key:
        symmetric key to be used for data encryption. If None, cipher_key will be used

    Returns
    -------

    """
    if not msg:
        return msg
    if 'enveloped_data' not in msg:
        raise NotValidMessage('msg was not packed')
    if 'signature' in msg:
        if not pub_key:
            raise ValueError('No public key specified to validate signature')
        signature = base64.b64decode(msg.get('signature').encode('ascii'))
        msg_to_validate = copy.deepcopy(msg)
        msg_to_validate.pop('signature')
        _fast_rsa_verify(json.dumps(msg_to_validate, sort_keys=True).encode('ascii'), signature, pub_key)

    cipher_key = base64.b64decode(msg.get('key', '').encode('ascii')) or cipher_key
    if cipher_key:
        if not priv_key:
            raise ValueError('No private key specified to decrpyt cipher_key')
        else:
            symmetric_key = _fast_rsa_decrypt(cipher_key, priv_key)

    enveloped_data = msg.get('enveloped_data')

    if symmetric_key:
        unloaded_data = decrypt(base64.b64decode(enveloped_data.encode('ascii')), symmetric_key)
    else:
        unloaded_data = base64.b64decode(enveloped_data.encode('ascii'))

    # Security: only safe (JSON) deserialization of inbound network data.
    # pickle.loads() executes arbitrary code, so the legacy pickle fallback is
    # OFF by default and must be explicitly opted into for a one-off migration
    # window via DM_ALLOW_PICKLE_DESERIALIZATION (truthy). Even when enabled,
    # every use is logged loudly so it can be detected and the window closed.
    try:
        data = json.loads(unloaded_data)
    except (json.JSONDecodeError, UnicodeDecodeError):
        import logging
        log = logging.getLogger(__name__)
        if os.environ.get('DM_ALLOW_PICKLE_DESERIALIZATION', '').lower() \
                not in ('1', 'true', 'yes', 'on'):
            log.error(
                "Rejected inbound message that is not valid JSON. The deprecated "
                "pickle deserialization fallback is disabled (CWE-502). Upgrade "
                "all mesh nodes to JSON serialization. To temporarily re-enable "
                "for a controlled migration window, set "
                "DM_ALLOW_PICKLE_DESERIALIZATION=true (NOT recommended)."
            )
            raise NotValidMessage(
                "Unable to deserialize message: payload is not valid JSON and "
                "pickle deserialization is disabled."
            )
        # WARNING: pickle.loads() can execute arbitrary code. Only reached when
        # the operator has explicitly opted in via env flag.
        log.warning(
            "SECURITY: deserializing an inbound message with pickle because "
            "DM_ALLOW_PICKLE_DESERIALIZATION is set. This is unsafe (CWE-502) "
            "and must be disabled once all nodes use JSON serialization."
        )
        try:
            data = pickle.loads(unloaded_data)
        except pickle.PickleError as e:
            raise NotValidMessage(f"Unable to deserialize message: {e}")

    return data
