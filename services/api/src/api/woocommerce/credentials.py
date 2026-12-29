"""At-rest encryption of the WooCommerce consumer key and secret (port of
src/extensions/general/woocommerce/lib/credentials.ts). The key is deployment-wide, not per tenant; what makes rows
useless off-server is that WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY never leaves the environment."""

from api.common import partner_credentials
from api.settings import settings

_KEY_NAME = "WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY"


def is_woocommerce_configured() -> bool:
  """Whether the integration is configured on this deployment."""
  return bool(settings.WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY)


def encrypt_credential(plaintext: str) -> str:
  return partner_credentials.encrypt_credential(_KEY_NAME, settings.WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY, plaintext)


def decrypt_credential(ciphertext: str) -> str:
  return partner_credentials.decrypt_credential(_KEY_NAME, settings.WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY, ciphertext)
