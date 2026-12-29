"""At-rest encryption of the Shopify custom-app client id and secret (port of
src/extensions/general/shopify/lib/credentials.ts). The key is deployment-wide, not per tenant; what makes rows useless
off-server is that SHOPIFY_CREDENTIALS_ENCRYPTION_KEY never leaves the environment."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from api.common import partner_credentials
from api.settings import settings

_KEY_NAME = "SHOPIFY_CREDENTIALS_ENCRYPTION_KEY"


@dataclass(frozen=True, slots=True)
class ShopifyCredentials:
  shop_domain: str
  client_id: str
  client_secret: str


def is_shopify_configured() -> bool:
  """Whether the integration is configured on this deployment."""
  return bool(settings.SHOPIFY_CREDENTIALS_ENCRYPTION_KEY)


def encrypt_credential(plaintext: str) -> str:
  return partner_credentials.encrypt_credential(_KEY_NAME, settings.SHOPIFY_CREDENTIALS_ENCRYPTION_KEY, plaintext)


def decrypt_credential(ciphertext: str) -> str:
  return partner_credentials.decrypt_credential(_KEY_NAME, settings.SHOPIFY_CREDENTIALS_ENCRYPTION_KEY, ciphertext)


def credentials_of(connection: Mapping[str, Any]) -> ShopifyCredentials:
  """Decrypted API credentials for an active connection."""
  if not connection["client_id_encrypted"] or not connection["client_secret_encrypted"]:
    raise ValueError("Connection has no stored credentials")
  return ShopifyCredentials(
    shop_domain=connection["shop_domain"],
    client_id=decrypt_credential(connection["client_id_encrypted"]),
    client_secret=decrypt_credential(connection["client_secret_encrypted"]),
  )
