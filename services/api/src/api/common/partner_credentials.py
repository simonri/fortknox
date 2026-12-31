"""The encoding every webshop integration stores its credentials with (the encryptCredential/decryptCredential pair that
src/extensions/general/{shopify,woocommerce,zettle}/lib/credentials.ts each carried): AES-256-GCM under the SHA-256 of the
integration's own environment key, base64url without padding, so a value Accounted stored opens unchanged."""

import base64

from api.common.aes_gcm import open_aes_gcm, seal_aes_gcm, sha256_key


def _key(key_name: str, key: str) -> bytes:
  if not key:
    raise RuntimeError(f"{key_name} is required")
  return sha256_key(key)


def encrypt_credential(key_name: str, key: str, plaintext: str) -> str:
  return base64.urlsafe_b64encode(seal_aes_gcm(_key(key_name, key), plaintext)).decode().rstrip("=")


def decrypt_credential(key_name: str, key: str, ciphertext: str) -> str:
  return open_aes_gcm(_key(key_name, key), base64.urlsafe_b64decode(ciphertext + "=" * (-len(ciphertext) % 4)))
