"""At-rest encryption of the Zettle OAuth refresh token (port of src/extensions/general/zettle/lib/credentials.ts). The
key is deployment-wide; what makes rows useless off-server is that ZETTLE_CREDENTIALS_ENCRYPTION_KEY never leaves the
environment."""

from collections.abc import Mapping
from typing import Any

from api.common import partner_credentials
from api.settings import settings

_KEY_NAME = "ZETTLE_CREDENTIALS_ENCRYPTION_KEY"


def is_zettle_configured() -> bool:
  """Whether the integration is configured on this deployment."""
  return bool(settings.ZETTLE_CLIENT_ID and settings.ZETTLE_CLIENT_SECRET and settings.ZETTLE_CREDENTIALS_ENCRYPTION_KEY)


def encrypt_credential(plaintext: str) -> str:
  return partner_credentials.encrypt_credential(_KEY_NAME, settings.ZETTLE_CREDENTIALS_ENCRYPTION_KEY, plaintext)


def decrypt_credential(ciphertext: str) -> str:
  return partner_credentials.decrypt_credential(_KEY_NAME, settings.ZETTLE_CREDENTIALS_ENCRYPTION_KEY, ciphertext)


def refresh_token_of(connection: Mapping[str, Any]) -> str:
  """Decrypted refresh token for an active connection."""
  if not connection["refresh_token_encrypted"]:
    raise ValueError("Connection has no stored refresh token")
  return decrypt_credential(connection["refresh_token_encrypted"])
