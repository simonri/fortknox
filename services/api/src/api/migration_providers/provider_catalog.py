"""The previous bookkeeping systems the migration wizard connects to, in the order the wizard offers them (port of
src/lib/providers/catalog.ts and underlag-import.ts, ported early by import_export.api.02). One list for the
extension, the workspace (its web copy) and the MCP connect card.

`sieViaApi`: the provider serves its general ledger as SIE over the API, so the wizard imports bookkeeping without a
manual SIE upload. WINT's "token" is the user's WINT login exchanged once for a JWT pair; it is gated server-side
(WINT_MIGRATION_ENABLED), and the extension's GET /status names the providers this deployment can connect.
"""

from typing import Final, Literal, NotRequired, TypedDict

type ProviderName = Literal["fortnox", "visma", "briox", "bokio", "bjornlunden", "wint"]


class TokenCredentials(TypedDict):
  """What a token provider's connect needs from the customer: one rule for the server's /submit-token check and both
  connect forms. `secret` is what the customer pastes for us to exchange (Björn Lundén has none: we hold the client
  credentials); `companyId` is the provider-side company or, for WINT, the login e-mail."""

  secret: bool
  companyId: bool


class MigrationProviderInfo(TypedDict):
  id: ProviderName
  name: str
  authType: Literal["oauth", "token"]
  sieViaApi: bool
  credentials: NotRequired[TokenCredentials]


MIGRATION_PROVIDERS: Final[tuple[MigrationProviderInfo, ...]] = (
  {"id": "fortnox", "name": "Fortnox", "authType": "oauth", "sieViaApi": True},
  {"id": "visma", "name": "Visma", "authType": "oauth", "sieViaApi": False},
  {"id": "bokio", "name": "Bokio", "authType": "token", "sieViaApi": False, "credentials": {"secret": True, "companyId": True}},
  {"id": "bjornlunden", "name": "Björn Lundén", "authType": "token", "sieViaApi": True, "credentials": {"secret": False, "companyId": True}},
  {"id": "briox", "name": "Briox", "authType": "token", "sieViaApi": True, "credentials": {"secret": True, "companyId": True}},
  {"id": "wint", "name": "WINT", "authType": "token", "sieViaApi": True, "credentials": {"secret": True, "companyId": True}},
)

MIGRATION_PROVIDER_IDS: Final[tuple[ProviderName, ...]] = tuple(p["id"] for p in MIGRATION_PROVIDERS)


def token_credentials(provider: str) -> TokenCredentials:
  """The credentials `provider`'s connect needs. A provider without an entry (the OAuth ones) gets what /submit-token
  has always demanded of them: a token, no company."""
  info = next((p for p in MIGRATION_PROVIDERS if p["id"] == provider), None)
  return (info.get("credentials") if info else None) or {"secret": True, "companyId": False}


def missing_token_credential(provider: str, api_token: str | None, company_id: str | None) -> Literal["secret", "companyId"] | None:
  """The first credential still missing, or None when the connect can be submitted."""
  needs = token_credentials(provider)
  if needs["secret"] and not api_token:
    return "secret"
  if needs["companyId"] and not company_id:
    return "companyId"
  return None


UNDERLAG_IMPORT_PROVIDERS: Final = ("fortnox", "bokio", "visma")
"""The providers whose voucher documents "Hämta underlag" can fetch."""


def supports_underlag_import(provider: str | None) -> bool:
  return provider in UNDERLAG_IMPORT_PROVIDERS


def provider_supports_sie(provider: str) -> bool:
  """Whether the provider's API can serve the ledger as SIE (sie-fetcher.ts providerSupportsSie). WINT qualifies
  although its v1 API has no SIE endpoint: the ledger is fetched voucher by voucher and rendered as SIE here."""
  return provider in ("fortnox", "briox", "bjornlunden", "wint")
