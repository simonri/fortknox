"""A company's provider connection with a live access token (port of src/lib/providers/resolve-consent.ts)."""

import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final, NotRequired, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt, db_message
from api.bookkeeping.rows import pg_row
from api.common.execution_budget import (
  ExecutionBudgetExceeded,
  check_execution_budget,
  current_execution_budget,
  query_in_execution_budget,
  with_execution_deadline,
)
from api.common.fetch_with_timeout import OAUTH_TIMEOUT_MS, is_timeout_error
from api.common.logger import create_logger
from api.migration_providers import provider_oauth
from api.migration_providers.consent_tokens import ConsentTokenPatch, ConsentTokenRow, read_consent_tokens, reseal_consent_tokens, update_consent_tokens
from api.migration_providers.provider_errors import (
  ConsentResolutionError,
  FortnoxOAuthError,
  ProviderCallError,
  classify_provider_error,
  is_missing_license_error,
)
from api.migration_providers.provider_oauth import TokenResponse

log = create_logger("providers/resolve-consent")

_PERSISTENCE_RESERVE_MS: Final = 5_000


class ResolvedConsent(TypedDict):
  consent: dict[str, Any]
  accessToken: str
  providerCompanyId: NotRequired[str | None]
  credentialRevision: NotRequired[str | None]
  """The revision of the credentials used, for a caller that records their failure."""


async def _refresh_within_budget(refresh: Callable[[], Awaitable[TokenResponse]]) -> TokenResponse:
  """Never rotate a token unless there is time left to save the returned pair."""
  budget = current_execution_budget()
  if budget is None:
    return await refresh()
  if budget.deadline - time.time() * 1000 < OAUTH_TIMEOUT_MS + _PERSISTENCE_RESERVE_MS:
    raise ExecutionBudgetExceeded("credential-refresh")
  return await with_execution_deadline(budget.deadline - _PERSISTENCE_RESERVE_MS, "credential-refresh", refresh)


async def _refresh(provider: str, tokens: ConsentTokenRow) -> TokenResponse:
  access_token, refresh_token = tokens["access_token"], tokens["refresh_token"]
  match provider:
    case "fortnox":
      return await provider_oauth.refresh_fortnox_token(provider_oauth.get_oauth_config("fortnox"), refresh_token)
    case "briox":
      return await provider_oauth.refresh_briox_token(refresh_token, access_token)
    case "wint":
      return await provider_oauth.refresh_wint_token(refresh_token)
    case _:
      return await provider_oauth.refresh_visma_token(provider_oauth.get_oauth_config(provider), refresh_token)


def _expires_at(refreshed: TokenResponse) -> str:
  return (datetime.now(UTC) + timedelta(seconds=refreshed["expires_in"])).isoformat()


async def _save_rotated_pair(
  session: AsyncSession, consent_id: str, patch: ConsentTokenPatch, *, credential_revision: str | None, token_expires_at: str | None
) -> DbResult:
  """Written and committed at once: the provider has retired the stored pair, so no later failure of the caller may roll the
  new one back."""
  saved = await update_consent_tokens(session, consent_id, patch, credential_revision=credential_revision, token_expires_at=token_expires_at)
  if saved.error is None:
    await session.commit()
  return saved


async def _renewed_meanwhile(session: AsyncSession, consent: dict[str, Any], tokens: ConsentTokenRow) -> ResolvedConsent | None:
  """The credentials a competing refresh or reconnect has stored since `tokens` were read, if any."""
  fresh = (await read_consent_tokens(session, consent["id"])).tokens
  if not fresh or not fresh["access_token"] or fresh["credential_revision"] == tokens["credential_revision"]:
    return None
  return {
    "consent": consent,
    "accessToken": fresh["access_token"],
    "providerCompanyId": fresh["provider_company_id"],
    "credentialRevision": fresh["credential_revision"],
  }


def _fortnox_failure(error: Exception, tokens: ConsentTokenRow) -> ProviderCallError:
  """Fortnox's refusal with its evidence: a rate limit, an outage or our own misconfiguration is no expired grant."""
  code = classify_provider_error(error) or "PROVIDER_UPSTREAM_ERROR"
  refusal = error if isinstance(error, FortnoxOAuthError) else None
  return ProviderCallError(
    code,
    "fortnox",
    f"Fortnox credential resolution failed ({code})",
    status=refusal.status if refusal else None,
    provider_code=refusal.provider_code if refusal else None,
    retry_after_seconds=refusal.retry_after_seconds if refusal else None,
    credential_revision=tokens["credential_revision"],
  )


def _refresh_failure(error: Exception, provider: str, consent_id: str) -> ProviderCallError:
  """The other providers' refresh failures: the connection must be authorized again, unless the integration licence is
  missing, which no reconnect cures before the customer has ordered it again."""
  reason = str(error)
  if is_missing_license_error(reason):
    log.error(f"Failed to refresh {provider} token for consent {consent_id}: the integration license is missing/inactive", {"reason": reason})
    return ProviderCallError(
      "PROVIDER_LICENSE_MISSING", provider, f"{provider} integration license missing/inactive; the customer must re-order it before reconnecting"
    )
  log.error(f"Failed to refresh {provider} token for consent {consent_id}: the connection must be re-authorized", {"reason": reason})
  return ProviderCallError("PROVIDER_AUTH_EXPIRED", provider, f"Token refresh failed for {provider}; the connection must be re-authorized")


async def _refreshed(session: AsyncSession, consent: dict[str, Any], tokens: ConsentTokenRow) -> ResolvedConsent:
  """The connection with a new token pair, stored. Providers rotate both tokens, so of two requests refreshing the same pair
  only one may store its result: the write is guarded on the pair it replaces, and the loser takes the winner's tokens
  instead of refreshing again, which would retire them."""
  provider, consent_id = consent["provider"], consent["id"]
  fortnox = provider == "fortnox"
  if not tokens["refresh_token"]:
    if fortnox:
      raise ProviderCallError(
        "PROVIDER_AUTH_EXPIRED",
        "fortnox",
        "Fortnox access token expired without a refresh token",
        provider_code="refresh_token_missing",
        credential_revision=tokens["credential_revision"],
      )
    raise ConsentResolutionError(401, "Access token expired and no refresh token available")

  try:
    refreshed = await _refresh_within_budget(lambda: _refresh(provider, tokens))
  except Exception as error:
    if isinstance(error, ExecutionBudgetExceeded) or is_timeout_error(error):
      raise
    check_execution_budget()
    if not fortnox:
      raise _refresh_failure(error, provider, consent_id) from error
    failure = _fortnox_failure(error, tokens)
    renewed = await _renewed_meanwhile(session, consent, tokens) if failure.code == "PROVIDER_AUTH_EXPIRED" else None
    if renewed is None:
      raise failure from error
    return renewed

  patch: ConsentTokenPatch = {
    "access_token": refreshed["access_token"],
    "token_expires_at": _expires_at(refreshed),
  }
  # OAuth lets a server leave the refresh token out of its answer: the stored one then stays in use.
  if "refresh_token" in refreshed:
    patch["refresh_token"] = refreshed["refresh_token"]
  guard: dict[str, str | None] = (
    {"credential_revision": tokens["credential_revision"], "token_expires_at": None}
    if fortnox
    else {"credential_revision": None, "token_expires_at": tokens["token_expires_at"]}
  )
  updated = await query_in_execution_budget(_save_rotated_pair(session, consent_id, patch, **guard))
  if updated.error is not None:
    log.error(
      f"Failed to persist rotated {provider} tokens for consent {consent_id}: the stored credentials are now invalid and the consent will break",
      {"reason": db_message(updated.error)},
    )
    raise ConsentResolutionError(
      500,
      "Token refresh succeeded at the provider but the rotated tokens could not be saved. "
      + "The stored credentials are no longer valid: disconnect the provider and re-enter the credentials.",
    )

  resolved: ResolvedConsent = {"consent": consent, "accessToken": refreshed["access_token"], "providerCompanyId": tokens["provider_company_id"]}
  if updated.first is None:
    fresh = (await read_consent_tokens(session, consent_id)).tokens
    if fresh and fresh["access_token"]:
      return {
        "consent": consent,
        "accessToken": fresh["access_token"],
        "providerCompanyId": fresh["provider_company_id"] or tokens["provider_company_id"],
        "credentialRevision": fresh["credential_revision"],
      }
    # The row is gone (a disconnect): the provider still takes our own pair for this run.
  elif fortnox:
    resolved["credentialRevision"] = updated.first["credential_revision"]
  return resolved


async def resolve_consent(session: AsyncSession, company_id: str, consent_id: str, *, rejected_access_token: str | None = None) -> ResolvedConsent:
  """The company's consent with a live access token, refreshed when it has expired, or when the token held is
  `rejected_access_token`: the one the provider just answered 401 to. The provider retires a token a moment before our
  clock does, so re-reading alone would hand the dead one back; a token another request has rotated since is not the
  refused one and is served as it is. A plaintext row from before tokens were sealed is sealed when it is served.

  Every `throw { status, message }` of the TS is a ConsentResolutionError, a missing consent (404) included."""
  found = await query_in_execution_budget(
    attempt(
      session,
      "SELECT * FROM provider_consents WHERE id = CAST(:id AS uuid) AND company_id = CAST(:company AS uuid) LIMIT 1",
      {"id": consent_id, "company": company_id},
    )
  )
  if found.first is None:
    raise ConsentResolutionError(404, "Consent not found")
  consent = pg_row(found.first)
  # 0: token submitted, the migration to come; 1: accepted.
  if consent["status"] not in (0, 1):
    raise ConsentResolutionError(403, "Consent is not in a valid status")
  provider = consent["provider"]
  if not provider:
    raise ConsentResolutionError(400, "Consent has no provider set: complete onboarding first")

  read = await read_consent_tokens(session, consent_id)
  tokens = read.tokens
  if tokens is None:
    raise ConsentResolutionError(401, "No tokens found for this consent: complete OAuth first")
  expires_at = tokens["token_expires_at"]
  expired = bool(expires_at) and datetime.fromisoformat(expires_at) < datetime.now(UTC)
  refused = rejected_access_token is not None and tokens["access_token"] == rejected_access_token
  # Bokio's private API tokens never expire.
  if provider != "bokio" and (expired or refused):
    if provider != "bjornlunden":
      return await _refreshed(session, consent, tokens)
    # Björn Lundén: our app's own token, which has no refresh token.
    refreshed = await _refresh_within_budget(provider_oauth.refresh_bjorn_lunden_token)
    patch: ConsentTokenPatch = {"access_token": refreshed["access_token"], "token_expires_at": _expires_at(refreshed)}
    await query_in_execution_budget(update_consent_tokens(session, consent_id, patch))
    return {"consent": consent, "accessToken": refreshed["access_token"], "providerCompanyId": tokens["provider_company_id"]}

  revision = await reseal_consent_tokens(session, consent_id, tokens) if read.plaintext else tokens["credential_revision"]
  resolved: ResolvedConsent = {"consent": consent, "accessToken": tokens["access_token"], "providerCompanyId": tokens["provider_company_id"]}
  if provider not in ("bokio", "bjornlunden"):
    resolved["credentialRevision"] = revision
  return resolved
