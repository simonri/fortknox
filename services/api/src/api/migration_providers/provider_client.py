"""Consents, OAuth one-time codes and the provider doors of the migration (port of
src/extensions/general/arcim-migration/lib/provider-client.ts and handoff-crypto.ts, started early by
import_export.api.02 for the routes; resolve_consent and fetch_accounting_accounts_direct are import_export.api.15's).

The TS module ran on the service client, which bypasses RLS, so its predicates were the only tenant boundary. The
statements here are raw SQL for the same reason and keep every one of those predicates. The routes call this module's
functions through the module, so a test replaces one the way the TS tests mocked it.
"""

import base64
import json
import re
import secrets
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, NamedTuple, NotRequired, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt, db_message
from api.bookkeeping.rows import pg_row
from api.common.aes_gcm import open_aes_gcm, seal_aes_gcm, sha256_key
from api.common.invariants.org_number import normalize_org_number, org_number_key
from api.common.js_error import js_str, js_trim
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.companies.org_number import check_source_org_number
from api.migration_providers import provider_oauth
from api.migration_providers.bjornlunden_client import BjornLundenApiError, BjornLundenClient, is_bjorn_lunden_scope_error
from api.migration_providers.bokio_client import BokioClient, bokio_error_code, normalize_bokio_access_token
from api.migration_providers.briox_client import BrioxApiError
from api.migration_providers.company_information import fetch_company_info_direct
from api.migration_providers.consent_tokens import ConsentTokenInput, save_consent_tokens
from api.migration_providers.provider_errors import BokioApiError, is_bokio_price_plan_error, subscription_refusal
from api.migration_providers.wint_client import WintApiError, WintClient
from api.settings import settings

log = create_logger("extensions/arcim-migration/provider-client")

# One of each, holding its rate limiter: what a submitted credential is probed with.
_bjorn_lunden_client: Final = BjornLundenClient()
_bokio_client: Final = BokioClient()
_wint_client: Final = WintClient()

type TokenInvalidKind = Literal[
  "credentials",
  "company-not-found",
  # BL: the User-Key opened a company that has not activated our integration.
  "integration-not-activated",
  # BL: no company could be bound to the User-Key at all.
  "company-key-not-found",
  # Bokio: the company's price plan has no API access. The token can be fine; the fix is the plan.
  "plan-no-api",
  # Bokio: what was pasted as the company id holds no GUID.
  "company-id-invalid",
]


class ProviderTokenInvalidError(Exception):
  """The provider actively rejected the submitted credentials (not a transient failure): PROVIDER_TOKEN_INVALID, so
  the wizard can tell the user to check what they pasted."""

  def __init__(self, message: str, kind: TokenInvalidKind = "credentials") -> None:
    super().__init__(message)
    self.kind: TokenInvalidKind = kind


class ConsentNotFoundError(Exception):
  """The consent does not exist or does not belong to the caller's company. The two are deliberately alike, so a
  caller cannot probe whether another tenant's consent exists: PROVIDER_CONSENT_NOT_FOUND (404)."""

  def __init__(self) -> None:
    super().__init__("Consent not found")


class ProviderCompanyMismatchError(Exception):
  """The credentials are valid but open a company whose org number is not the one being imported into
  (PROVIDER_COMPANY_MISMATCH, 422). Without it a foreign legal entity's customers, suppliers and invoices land in this
  ledger and nothing errors. Carries both org numbers and the opened company's name for the message."""

  def __init__(self, expected_org_number: str, actual_org_number: str, actual_company_name: str | None) -> None:
    super().__init__(f"Provider company mismatch: credentials open {actual_org_number}, but the target company is {expected_org_number}")
    self.expected_org_number = expected_org_number
    self.actual_org_number = actual_org_number
    self.actual_company_name = actual_company_name


# ── Consent lifecycle ────────────────────────────────────────────────────────────────────────────────────────────


class ConsentRecord(TypedDict):
  id: str
  name: str
  provider: str
  status: int
  orgNumber: str | None
  companyName: str | None
  createdAt: NotRequired[str]
  updatedAt: NotRequired[str]


def _consent(row: dict[str, Any], *, dates: bool = False) -> ConsentRecord:
  row = pg_row(row)
  record: ConsentRecord = {
    "id": row["id"],
    "name": row["name"],
    "provider": row["provider"],
    "status": row["status"],
    "orgNumber": row["org_number"],
    "companyName": row["company_name"],
  }
  if dates:
    record["createdAt"] = row["created_at"]
    record["updatedAt"] = row["updated_at"]
  return record


def _refused(result: DbResult) -> str:
  return db_message(result.error) if result.error is not None else "undefined"


async def create_consent(
  session: AsyncSession, company_id: str, provider: str, name: str, org_number: str | None = None, company_name: str | None = None
) -> ConsentRecord:
  created = await attempt(
    session,
    """INSERT INTO provider_consents (company_id, name, provider, org_number, company_name, status)
       VALUES (CAST(:c AS uuid), :name, :provider, :org, :company, 0) RETURNING *""",
    {"c": company_id, "name": name, "provider": provider, "org": org_number, "company": company_name},
  )
  if created.error is not None or created.first is None:
    raise RuntimeError(f"Failed to create consent: {_refused(created)}")
  return _consent(created.first)


async def list_consents(session: AsyncSession, company_id: str) -> list[ConsentRecord]:
  """The company's consents that are created (0) or accepted (1), newest first."""
  found = await attempt(
    session, "SELECT * FROM provider_consents WHERE company_id = CAST(:c AS uuid) AND status IN (0, 1) ORDER BY created_at DESC", {"c": company_id}
  )
  if found.error is not None:
    raise RuntimeError(f"Failed to list consents: {_refused(found)}")
  return [_consent(row, dates=True) for row in found.rows]


async def get_consent(session: AsyncSession, consent_id: str, owner_company_id: str) -> ConsentRecord:
  """A consent, scoped to the company that owns it. Another company's consent raises the same ConsentNotFoundError as
  one that does not exist (an id that is no uuid included)."""
  found = await attempt(
    session,
    "SELECT * FROM provider_consents WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": consent_id, "c": owner_company_id},
  )
  if found.error is not None or found.first is None:
    raise ConsentNotFoundError
  return _consent(found.first)


async def delete_consent(session: AsyncSession, consent_id: str) -> None:
  for table in ("provider_consent_tokens", "provider_otc"):
    await attempt(session, f"DELETE FROM {table} WHERE consent_id = CAST(CAST(:id AS text) AS uuid)", {"id": consent_id})
  deleted = await attempt(session, "DELETE FROM provider_consents WHERE id = CAST(CAST(:id AS text) AS uuid)", {"id": consent_id})
  if deleted.error is not None:
    raise RuntimeError(f"Failed to delete consent: {_refused(deleted)}")


async def accept_consent(session: AsyncSession, consent_id: str) -> None:
  """Mark the consent accepted. The TS never read the update's error, so a refused one is silent here too."""
  await attempt(session, "UPDATE provider_consents SET status = 1 WHERE id = CAST(CAST(:id AS text) AS uuid)", {"id": consent_id})


# ── OAuth state ──────────────────────────────────────────────────────────────────────────────────────────────────


class OtcResponse(TypedDict):
  code: str
  consentId: str
  expiresAt: str


def _new_code() -> str:
  """randomBytes(32).toString('base64url')."""
  return secrets.token_urlsafe(32)


def _iso(moment: datetime) -> str:
  return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


async def generate_otc(
  session: AsyncSession, consent_id: str, initiated_by_user_id: str, origin: str | None = None, expires_in_minutes: int = 10
) -> OtcResponse:
  """Mint a one-time code bound to a consent. The code doubles as the OAuth `state`: an opaque random identifier for a
  server-written row, from which the callback resolves the consent instead of from anything the browser carried. Ten
  minutes, because every extra one widens the window in which a leaked state can still be used. The row remembers the
  user who clicked connect, so the callback can insist that the same user's session completes the flow."""
  code = _new_code()
  expires_at = datetime.now(UTC) + timedelta(minutes=expires_in_minutes)
  created = await attempt(
    session,
    """INSERT INTO provider_otc (code, consent_id, user_id, origin, expires_at)
       VALUES (:code, CAST(:consent AS uuid), CAST(:user AS uuid), :origin, :expires)""",
    {"code": code, "consent": consent_id, "user": initiated_by_user_id, "origin": origin, "expires": expires_at},
  )
  if created.error is not None:
    raise RuntimeError(f"Failed to generate OTC: {_refused(created)}")
  return {"code": code, "consentId": consent_id, "expiresAt": _iso(expires_at)}


class ResolvedOAuthState(TypedDict):
  """What a live OAuth state row resolves to: the flow the callback belongs to."""

  consentId: str
  provider: str
  companyId: str
  """The company that owns the consent, read server-side, never from the callback."""
  userId: str | None
  origin: str | None


class ResolvedHandoff(ResolvedOAuthState):
  providerCode: str | None
  providerError: str | None


async def _resolve_state_row(session: AsyncSession, row: dict[str, Any]) -> ResolvedOAuthState | None:
  """The one definition behind consume_oauth_state, peek_oauth_state and consume_handoff: the provider and the owning
  company come from the consent row, written at connect time, never from the callback query."""
  consent = (await attempt(session, "SELECT provider, company_id::text FROM provider_consents WHERE id = :id", {"id": row["consent_id"]})).first
  if not consent or not consent["provider"] or not consent["company_id"]:
    return None
  return {
    "consentId": str(row["consent_id"]),
    "provider": consent["provider"],
    "companyId": consent["company_id"],
    "userId": str(row["user_id"]) if row["user_id"] else None,
    "origin": row["origin"],
  }


_LIVE_STATE = "used_at IS NULL AND provider_code IS NULL AND provider_error IS NULL AND expires_at > clock_timestamp()"
"""A state a callback can still use: unused, not a handoff row, unexpired."""


async def consume_oauth_state(session: AsyncSession, state: str) -> ResolvedOAuthState | None:
  """Atomically consume an OAuth `state` and resolve what it was minted for (a callback that carries a code).

  The single UPDATE is the whole check: a replayed callback waits on the row lock, re-evaluates the predicate and
  matches nothing. None for every failure (unknown, expired, consumed, deleted consent), and callers must not tell
  them apart: that is the oracle this function exists to remove."""
  consumed = await attempt(
    session,
    f"UPDATE provider_otc SET used_at = clock_timestamp() WHERE code = :code AND {_LIVE_STATE} RETURNING consent_id, user_id, origin",
    {"code": state},
  )
  if consumed.error is not None or consumed.first is None:
    return None
  return await _resolve_state_row(session, consumed.first)


async def peek_oauth_state(session: AsyncSession, state: str) -> ResolvedOAuthState | None:
  """The same row under the same predicates, read without spending it: for a callback that carries a provider error
  and no code. Nothing is exchanged there, and spending the state answered a second delivery of the same cancel with
  the session error and threw away an approval made after going Back at the provider."""
  row = await attempt(session, f"SELECT consent_id, user_id, origin FROM provider_otc WHERE code = :code AND {_LIVE_STATE}", {"code": state})
  if row.error is not None or row.first is None:
    return None
  return await _resolve_state_row(session, row.first)


async def move_open_logins(session: AsyncSession, from_consent_ids: list[str], to_consent_id: str) -> int:
  """Move the logins still open on `from_consent_ids` onto `to_consent_id`, before /connect deletes the earlier
  attempts, so a login window left open from an earlier click finishes on the new attempt. A failed move logs and
  answers 0: that costs the open window, never the new connect."""
  if not from_consent_ids:
    return 0
  moved = await attempt(
    session,
    f"UPDATE provider_otc SET consent_id = CAST(:to AS uuid) WHERE consent_id = ANY(CAST(:from AS uuid[])) AND {_LIVE_STATE} RETURNING code",
    {"to": to_consent_id, "from": from_consent_ids},
  )
  if moved.error is not None:
    log.warn("open provider logins could not be moved to the new connect", {"toConsentId": to_consent_id, "reason": _refused(moved)})
    return 0
  return len(moved.rows)


async def consent_holds_tokens(session: AsyncSession, consent_id: str) -> bool:
  """Whether the consent already holds provider tokens: the login renews a connection rather than making the first
  one. A failed read answers False."""
  found = await attempt(session, "SELECT 1 AS one FROM provider_consent_tokens WHERE consent_id = CAST(CAST(:id AS text) AS uuid) LIMIT 1", {"id": consent_id})
  return found.first is not None


async def oauth_state_rejection_reason(session: AsyncSession, code: str) -> Literal["unknown", "used", "expired", "handoff"]:
  """Why a token the callback has just rejected was dead, for the server log only: the caller's answer stays the one
  generic sentence. Read after the rejection, so it decides nothing, and never raises."""
  try:
    found = await attempt(
      session,
      """SELECT used_at IS NOT NULL AS used, expires_at <= clock_timestamp() AS expired,
                provider_code IS NOT NULL OR provider_error IS NOT NULL AS handoff
           FROM provider_otc WHERE code = :code""",
      {"code": code},
    )
  except Exception:
    return "unknown"
  row = found.first
  if row is None:
    return "unknown"
  return "used" if row["used"] else "expired" if row["expired"] else "handoff" if row["handoff"] else "unknown"


# ── White-label handoff ──────────────────────────────────────────────────────────────────────────────────────────


def _handoff_key() -> bytes:
  """The handoff's own key purpose under the server secret (FORTKNOX_CREDENTIALS_ENCRYPTION_KEY, as every value
  Accounted sealed under its service-role key)."""
  if not settings.CREDENTIALS_ENCRYPTION_KEY:
    raise ValueError("CREDENTIALS_ENCRYPTION_KEY is required")
  return sha256_key("arcim-migration:handoff:v1:" + settings.CREDENTIALS_ENCRYPTION_KEY)


def encrypt_handoff_value(plaintext: str, context: str) -> str:
  return "v1:" + base64.urlsafe_b64encode(seal_aes_gcm(_handoff_key(), plaintext, context)).decode().rstrip("=")


def decrypt_handoff_value(ciphertext: str, context: str) -> str:
  if not ciphertext.startswith("v1:"):
    raise ValueError("Invalid OAuth handoff ciphertext")
  encoded = ciphertext[3:]
  return open_aes_gcm(_handoff_key(), base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)), context)


def _handoff_context(code: str, consent_id: str, user_id: str | None, origin: str, column: str) -> str:
  return json.dumps([code, consent_id, user_id, origin, column], ensure_ascii=False, separators=(",", ":"))


async def mint_handoff(
  session: AsyncSession, consent_id: str, user_id: str, origin: str, *, provider_code: str | None = None, provider_error: str | None = None
) -> OtcResponse:
  """The two-minute row that carries the provider's answer, encrypted, to the brand's own domain."""
  code = _new_code()
  expires_at = datetime.now(UTC) + timedelta(minutes=2)

  def seal(value: str | None, column: str) -> str | None:
    return None if value is None else encrypt_handoff_value(value, _handoff_context(code, consent_id, user_id, origin, column))

  created = await attempt(
    session,
    """INSERT INTO provider_otc (code, consent_id, user_id, origin, provider_code, provider_error, expires_at)
       VALUES (:code, CAST(:consent AS uuid), CAST(:user AS uuid), :origin, :provider_code, :provider_error, :expires)""",
    {
      "code": code,
      "consent": consent_id,
      "user": user_id,
      "origin": origin,
      "provider_code": seal(provider_code, "provider_code"),
      "provider_error": seal(provider_error, "provider_error"),
      "expires": expires_at,
    },
  )
  if created.error is not None:
    raise RuntimeError(f"Failed to mint OAuth handoff: {_refused(created)}")
  return {"code": code, "consentId": consent_id, "expiresAt": _iso(expires_at)}


async def consume_handoff(session: AsyncSession, code: str, origin: str) -> ResolvedHandoff | None:
  """Claim an unexpired handoff (atomic DELETE RETURNING): only the origin it was minted for can. Tampered or
  unreadable credentials get the same rejection as an unknown one, and the row is gone either way."""
  consumed = await attempt(
    session,
    """DELETE FROM provider_otc
        WHERE code = :code AND origin = :origin AND used_at IS NULL AND expires_at > clock_timestamp()
          AND (provider_code IS NOT NULL OR provider_error IS NOT NULL)
    RETURNING consent_id, user_id, origin, provider_code, provider_error""",
    {"code": code, "origin": origin},
  )
  row = consumed.first
  if consumed.error is not None or row is None:
    return None
  state = await _resolve_state_row(session, row)
  if state is None:
    return None

  def opened(column: str) -> str | None:
    value = row[column]
    return None if value is None else decrypt_handoff_value(value, _handoff_context(code, state["consentId"], state["userId"], row["origin"], column))

  try:
    return {**state, "providerCode": opened("provider_code"), "providerError": opened("provider_error")}
  except Exception:
    return None


# ── Provider logins ─────────────────────────────────────────────────────────────────────────────────────────────


def _oauth_config(provider: str, redirect_uri: str) -> provider_oauth.OAuthConfig:
  config = provider_oauth.get_oauth_config(provider)
  return replace(config, redirect_uri=redirect_uri) if redirect_uri else config


async def get_auth_url(provider: str, state: str, redirect_uri: str, *, document_scopes: bool | None = None) -> str:
  """The provider's authorization URL. `document_scopes` asks Fortnox for the voucher-attachment scopes as well: opt-in,
  so only a user who wants their underlag is put in front of the extra permissions and their licences."""
  config = _oauth_config(provider, redirect_uri)
  if provider == "fortnox":
    return provider_oauth.build_fortnox_auth_url(config, state=state, scopes=provider_oauth.fortnox_consent_scopes(documents=document_scopes))
  if provider == "visma":
    return provider_oauth.build_visma_auth_url(config, state=state)
  raise ValueError(f"OAuth is not supported for provider: {provider}")


def _expires_at(tokens: provider_oauth.TokenResponse) -> str:
  return _iso(datetime.now(UTC) + timedelta(seconds=float(tokens["expires_in"])))


async def exchange_auth_token(session: AsyncSession, consent_id: str, provider: str, code: str, redirect_uri: str) -> None:
  """Exchange an OAuth code, check whose company the tokens open and store them on the consent.

  The user may have signed in to another Fortnox or Visma company than the one this consent belongs to:
  ProviderCompanyMismatchError is raised before anything is stored, so a foreign ledger is never imported. The org number
  the tokens open is recorded as the consent's durable source identity, which the migration job's idempotency is keyed
  on; without one reported the column is left as it is."""
  config = _oauth_config(provider, redirect_uri)
  if provider == "fortnox":
    tokens = await provider_oauth.exchange_fortnox_code(config, code)
  elif provider == "visma":
    tokens = await provider_oauth.exchange_visma_code(config, code)
  else:
    raise ValueError(f"OAuth exchange not supported for provider: {provider}")
  expires_at = _expires_at(tokens)
  org_number = await _exchanged_org_number(session, consent_id, provider, tokens["access_token"])

  saved = await save_consent_tokens(
    session,
    {
      "consent_id": consent_id,
      "provider": provider,
      "access_token": tokens["access_token"],
      "refresh_token": tokens["refresh_token"],
      "token_expires_at": expires_at,
    },
  )
  if saved.error is not None:
    raise RuntimeError("Provider credentials could not be saved")
  accepted = await attempt(
    session,
    "UPDATE provider_consents SET status = 1, org_number = COALESCE(CAST(:org AS text), org_number) WHERE id = CAST(CAST(:id AS text) AS uuid)",
    {"org": org_number, "id": consent_id},
  )
  if accepted.error is not None:
    raise RuntimeError("Provider connection could not be accepted")


async def _exchanged_org_number(session: AsyncSession, consent_id: str, provider: str, access_token: str) -> str | None:
  """The org number the fresh token opens, checked against the company that owns the consent. Only a confident mismatch
  blocks: a company-information call that fails (a scope the app lacks, a hiccup) is no verdict on identity."""
  try:
    info = await fetch_company_info_direct(provider, access_token)
  except Exception as error:
    log.warn(
      "provider company information unavailable after OAuth exchange; org-number check skipped",
      {"provider": provider, "consentId": consent_id, "reason": str(error)},
    )
    return None
  if not org_number_key((info or {}).get("organizationNumber")):
    return None
  consent = await attempt(session, "SELECT company_id::text FROM provider_consents WHERE id = CAST(CAST(:id AS text) AS uuid)", {"id": consent_id})
  if consent.first is None:
    return None
  return await _provider_org_number_matching_company(session, consent.first["company_id"], info)


# ── Submitted credentials ────────────────────────────────────────────────────────────────────────────────────────

_GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


def bokio_company_id_from(pasted: str) -> str | None:
  """The Bokio company id in what the user pasted: the GUID itself, or the address of a Bokio page that holds exactly
  one. None when there is none, or more than one to choose from."""
  found = {guid.lower(): guid for guid in _GUID.findall(pasted)}
  return next(iter(found.values())) if len(found) == 1 else None


async def _label_consent(session: AsyncSession, consent_id: str, company_name: str | None, org_number: str | None) -> None:
  """Name the consent after the company the credentials opened, which the wizard shows. A value the provider did not
  report leaves the column alone. The TS never read the update's error."""
  if company_name or org_number:
    await attempt(
      session,
      """UPDATE provider_consents SET company_name = COALESCE(CAST(:name AS text), company_name), org_number = COALESCE(CAST(:org AS text), org_number)
          WHERE id = CAST(CAST(:id AS text) AS uuid)""",
      {"name": company_name or None, "org": org_number or None, "id": consent_id},
    )


def _name_of(value: Any) -> str:
  return js_trim(value) if isinstance(value, str) else ""


class _Credentials(NamedTuple):
  """What lands in provider_consent_tokens."""

  access_token: str
  refresh_token: str | None = None
  expires_at: str | None = None
  provider_company_id: str | None = None


async def _bjorn_lunden_credentials(session: AsyncSession, consent_id: str, user_key: str | None) -> _Credentials:
  """BL's token is our app's own; the pasted User-Key is proven to open a company before anything is stored. BL answers
  an unknown key with a 500, so the probe never retries."""
  if not user_key:
    raise ProviderTokenInvalidError("Björn Lundén requires a company key (User-Key)")
  tokens = await provider_oauth.refresh_bjorn_lunden_token()
  expires_at = _expires_at(tokens)
  try:
    details = await _bjorn_lunden_client.get(tokens["access_token"], user_key, "/details", retry=False)
  except BjornLundenApiError as error:
    if is_bjorn_lunden_scope_error(error):
      message = "Björn Lundén: the company behind this User-Key has not activated the integration (no scopes granted to the service provider)"
      raise ProviderTokenInvalidError(message, "integration-not-activated") from error
    # 401 is our own token being refused, 429 and 502 to 504 pass: none of them is a verdict on the pasted key.
    if error.status_code in (401, 429) or error.status_code >= 501:
      raise
    if error.status_code in (500, 404):
      raise ProviderTokenInvalidError(f"Björn Lundén found no company for the key (HTTP {error.status_code})", "company-key-not-found") from error
    raise ProviderTokenInvalidError(f"Björn Lundén rejected the company key (HTTP {error.status_code})") from error
  await _label_consent(session, consent_id, _name_of(details.get("name")) if isinstance(details, dict) else None, None)
  return _Credentials(tokens["access_token"], None, expires_at, user_key)


async def _briox_credentials(account_id: str | None, application_token: str) -> _Credentials:
  """The pasted application token works once: it is exchanged for the pair every later call needs."""
  if not account_id:
    raise ProviderTokenInvalidError("Briox requires an account ID (clientid)")
  try:
    tokens = await provider_oauth.exchange_briox_code(account_id, application_token)
  except BrioxApiError as error:
    if error.status_code < 500 and error.status_code != 429:
      raise ProviderTokenInvalidError(f"Briox rejected the credentials (HTTP {error.status_code})") from error
    raise
  return _Credentials(tokens["access_token"], tokens["refresh_token"], _expires_at(tokens), account_id)


async def _bokio_credentials(session: AsyncSession, consent_id: str, pasted_token: str, pasted_company_id: str | None, company_id: str) -> _Credentials:
  """A Bokio token is scoped to one company and the company id is typed in by hand, so both are proven through the
  company-information endpoint, which also says whose company it is."""
  access_token = normalize_bokio_access_token(pasted_token)
  pasted = js_trim(pasted_company_id or "")
  if not access_token:
    raise ProviderTokenInvalidError("Bokio requires an integration token")
  if not pasted:
    raise ProviderTokenInvalidError("Bokio requires a company id", "company-not-found")
  # Decided here: Bokio answers a value without a GUID with a 400, which reads as "try again".
  bokio_company_id = bokio_company_id_from(pasted)
  if not bokio_company_id:
    raise ProviderTokenInvalidError("Bokio company id holds no GUID", "company-id-invalid")
  try:
    company = await _bokio_client.get_company(access_token, bokio_company_id)
  except BokioApiError as error:
    # Only 401 and 403 are verdicts on the token.
    if error.status_code not in (401, 403):
      raise
    # The status and Bokio's error code, so refusals can be counted by cause: never the token or the body.
    log.warn(
      "Bokio refused the integration token probe", {"consentId": consent_id, "status": error.status_code, "bokioErrorCode": bokio_error_code(error.body)}
    )
    if is_bokio_price_plan_error(error):
      raise ProviderTokenInvalidError("Bokio plan has no API access (HTTP 403)", "plan-no-api") from error
    raise ProviderTokenInvalidError(f"Bokio rejected the integration token (HTTP {error.status_code})") from error
  if not company:
    raise ProviderTokenInvalidError("Bokio does not know that company id", "company-not-found")

  name, reported = _name_of(company.get("name")), company.get("organizationNumber")
  await _refuse_provider_of_other_company(session, company_id, reported, name or None)
  await _label_consent(session, consent_id, name, normalize_org_number(reported))
  return _Credentials(access_token, provider_company_id=bokio_company_id)


async def _wint_credentials(session: AsyncSession, consent_id: str, password: str, login: str | None, company_id: str) -> _Credentials:
  """WINT has no API keys: the login is exchanged here, once, for a token pair, and neither the password nor the mail is
  stored or logged. The token then says which company it opens."""
  mail = js_trim(login or "")
  if "@" not in mail:
    raise ProviderTokenInvalidError("WINT requires the login e-mail address")
  try:
    tokens = await provider_oauth.login_wint(mail, password)
  except provider_oauth.WintLoginRejectedError as error:
    raise ProviderTokenInvalidError(f"WINT rejected the login ({error.state})") from error
  except WintApiError as error:
    if error.status_code < 500 and error.status_code != 429:
      raise ProviderTokenInvalidError(f"WINT rejected the login (HTTP {error.status_code})") from error
    raise
  expires_at = _expires_at(tokens)

  company = await _wint_client.get(tokens["access_token"], "/api/Auth")
  name, reported = _name_of(company.get("Name")), company.get("Org")
  await _refuse_provider_of_other_company(session, company_id, reported, name or None)
  await _label_consent(session, consent_id, name, normalize_org_number(reported))
  wint_id = company.get("Id")
  return _Credentials(tokens["access_token"], tokens["refresh_token"] or None, expires_at, None if wint_id is None else js_str(wint_id))


async def submit_provider_token(
  session: AsyncSession, consent_id: str, provider: str, api_token: str, provider_company_id: str | None, owner_company_id: str
) -> None:
  """Probe the submitted credentials at the provider and store them on the consent, which must belong to
  `owner_company_id`: checked before any write, and another company's consent answers like one that does not exist. The
  consent stays at status 0 until the migration or the SIE import completes. Raises ProviderTokenInvalidError,
  ProviderCompanyMismatchError or ConsentNotFoundError."""
  owned = await attempt(
    session,
    "SELECT id FROM provider_consents WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)",
    {"id": consent_id, "c": owner_company_id},
  )
  if owned.first is None:
    raise ConsentNotFoundError
  if provider == "bjornlunden":
    credentials = await _bjorn_lunden_credentials(session, consent_id, provider_company_id)
  elif provider == "briox":
    credentials = await _briox_credentials(provider_company_id, api_token)
  elif provider == "bokio":
    credentials = await _bokio_credentials(session, consent_id, api_token, provider_company_id, owner_company_id)
  elif provider == "wint":
    credentials = await _wint_credentials(session, consent_id, api_token, provider_company_id, owner_company_id)
  else:
    credentials = _Credentials(api_token, provider_company_id=provider_company_id)

  row: ConsentTokenInput = {
    "consent_id": consent_id,
    "provider": provider,
    "access_token": credentials.access_token,
    "refresh_token": credentials.refresh_token,
    "token_expires_at": credentials.expires_at,
  }
  if credentials.provider_company_id is not None:
    row["provider_company_id"] = credentials.provider_company_id
  # The TS never read the upsert's error.
  await save_consent_tokens(session, row)


class ResolvedConsent(TypedDict):
  consent: dict[str, Any]
  accessToken: str
  providerCompanyId: NotRequired[str | None]
  credentialRevision: NotRequired[str]
  """The revision of the credentials used, for a caller that records their failure."""


async def resolve_consent(session: AsyncSession, company_id: str, consent_id: str, *, rejected_access_token: str | None = None) -> ResolvedConsent:
  """The company's consent with a live access token, refreshed when it has expired, or when the token held is
  `rejected_access_token`: the one the provider just answered 401 to. Every `throw { status, message }` of the TS is a
  ConsentResolutionError, a missing consent (404) included; failure_code and the reconcile route read its status."""
  raise PortStub("src/lib/providers/resolve-consent.ts:resolveConsent")


async def fetch_accounting_accounts_direct(provider: str, access_token: str) -> list[dict[str, Any]]:
  """The provider's chart as `{accountNumber, name, vatCode?, active}`; empty for a provider that reports no codes."""
  raise PortStub("src/lib/providers/provider-data-fetcher.ts:fetchAccountingAccountsDirect")


# ── Source identity ──────────────────────────────────────────────────────────────────────────────────────────────

type SourceIdentityOutcome = Literal["present", "filled", "unavailable"]


def _has_identity(value: Any) -> bool:
  """Mirrors create_provider_migration_job's account key: separators do not make an identity."""
  return isinstance(value, str) and any(character.isalnum() for character in value)


async def _refuse_provider_of_other_company(session: AsyncSession, company_id: str, reported: Any, company_name: str | None) -> None:
  """Raise ProviderCompanyMismatchError when the provider's org number is confidently another company's. A number missing
  on either side is not evidence of anything; one held only in the settings counts, and one whose check digit fails is
  still compared."""
  provider_key = org_number_key(reported)
  if not provider_key:
    return
  check = await check_source_org_number(session, company_id, reported)
  company_key = org_number_key(check.company_org_number)
  if check.mismatch and company_key:
    raise ProviderCompanyMismatchError(company_key, provider_key, company_name)


async def _provider_org_number_matching_company(session: AsyncSession, company_id: str, info: Mapping[str, Any] | None) -> str | None:
  """The provider's org number, normalised, after checking it against the company's own; None when the provider reported
  no valid number."""
  reported = (info or {}).get("organizationNumber")
  await _refuse_provider_of_other_company(session, company_id, reported, js_trim((info or {}).get("companyName") or "") or None)
  return normalize_org_number(reported)


async def ensure_consent_source_identity(session: AsyncSession, company_id: str, consent_id: str) -> SourceIdentityOutcome:
  """Make sure a consent carries the provider company's durable identity before a migration job is created for it.

  The job keys every imported source record on the consent's org number or the provider's tenant id, which survive an
  OAuth reconnect; Fortnox and Visma consents connected before the exchange recorded the org number have neither. It is
  filled in from what the credentials actually open, behind the exchange's mismatch guard, never copied from the company.
  Idempotent: only a still-empty column is written. A provider failure is 'unavailable' and create_provider_migration_job
  reports the missing identity, except a refusal of the customer's subscription, which every register call would repeat:
  that one is raised."""
  consent = (
    await attempt(
      session,
      "SELECT provider, org_number FROM provider_consents WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status IN (0, 1)",
      {"id": consent_id, "c": company_id},
    )
  ).first
  if consent is None or not consent["provider"]:
    return "unavailable"
  if _has_identity(consent["org_number"]):
    return "present"
  tokens = (await attempt(session, "SELECT provider_company_id FROM provider_consent_tokens WHERE consent_id = CAST(:id AS uuid)", {"id": consent_id})).first
  if tokens is None:
    return "unavailable"
  if _has_identity(tokens["provider_company_id"]):
    return "present"

  provider = consent["provider"]
  try:
    resolved = await resolve_consent(session, company_id, consent_id)
    info = await fetch_company_info_direct(provider, resolved["accessToken"], resolved.get("providerCompanyId"))
  except Exception as error:
    if subscription_refusal(error):
      raise
    status = getattr(error, "status_code", None) or getattr(error, "status", None)
    body = getattr(error, "body", None)
    log.warn(
      "provider company information unavailable; source identity not filled",
      {
        "provider": provider,
        "consentId": consent_id,
        "reason": str(error),
        **({"status": status} if isinstance(status, int) else {}),
        **({"body": body[:300]} if isinstance(body, str) and body else {}),
      },
    )
    return "unavailable"

  org_number = await _provider_org_number_matching_company(session, company_id, info)
  if not org_number:
    log.warn("provider reported no valid org number; source identity not filled", {"provider": provider, "consentId": consent_id})
    return "unavailable"
  written = await attempt(
    session,
    """UPDATE provider_consents SET org_number = :org
        WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND (org_number IS NULL OR org_number = '')""",
    {"org": org_number, "id": consent_id, "c": company_id},
  )
  if written.error is not None:
    log.warn("source identity could not be saved", {"provider": provider, "consentId": consent_id, "reason": db_message(written.error)})
    return "unavailable"
  return "filled"
