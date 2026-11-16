"""Own-credentials seam for the connector partition (port of src/lib/entitlements/own-credentials.ts).

A self-host that runs an upstream on its OWN credentials (its own Enable Banking AISP registration, its own
Skatteverket API client, its own Peppol access point) provides that service itself: it must never be connector-gated
for it, exactly like every other local capability. Connector mode = connector key present AND no own credentials.

The settings fields are the ones the banking, skatteverket and invoicing modules activate on (Accounted's
ENABLE_BANKING_*, SKATTEVERKET_*_CLIENT_ID and QVALIA_*, with the FORTKNOX_ prefix). Read at call time; any non-empty
value counts, as `!!process.env.X` did.
"""

from api.companies.entitlement_keys import CAPABILITY
from api.settings import settings


def has_own_enable_banking_credentials() -> bool:
  """True when the instance would use its own Enable Banking credentials."""
  return bool(
    settings.ENABLE_BANKING_PRIVATE_KEY_PRODUCTION
    or settings.ENABLE_BANKING_PRIVATE_KEY
    or settings.ENABLE_BANKING_APP_ID_PRODUCTION
    or settings.ENABLE_BANKING_APP_ID
  )


def has_own_skatteverket_credentials() -> bool:
  """True when the instance would use its own Skatteverket OAuth client."""
  return bool(settings.SKATTEVERKET_OAUTH2_CLIENT_ID or settings.SKATTEVERKET_APIGW_CLIENT_ID)


def has_own_peppol_credentials() -> bool:
  """True when the instance would use its own Peppol access point (Qvalia partner keys)."""
  return bool(settings.QVALIA_API_KEY or settings.QVALIA_PARTNER_REG_NO)


def has_own_credentials_for(key: str) -> bool:
  """Whether this instance provides the connector capability from its own credentials. org_lookup and migration have
  no own-credentials form: they run exclusively on services the operator of the hosted product runs."""
  if key == CAPABILITY.bank_sync:
    return has_own_enable_banking_credentials()
  if key == CAPABILITY.skatteverket:
    return has_own_skatteverket_credentials()
  if key == CAPABILITY.peppol:
    return has_own_peppol_credentials()
  return False
