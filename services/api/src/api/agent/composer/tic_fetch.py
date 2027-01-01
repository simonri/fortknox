"""The company's TIC profile, cached on companies.tic_snapshot (port of src/lib/agent/composer/tic-fetch.ts), for the company's own
refresh (api.companies.tic_refresh) and the reopening of a closed year.

One profile costs about 13 Lens calls of a monthly budget of about 3 000, so the cache decides. A snapshot is reused for a week, and
one with sections a detail call could not fill for an hour: the calls that did answer come from the shared 24 h response cache, and
a refused one costs nothing. The profile comes from the integration that registers the service, as core never imports it; with none
registered the cache is all there is."""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.org_number import same_registration
from api.common.js_error import error_message
from api.common.js_json import js_stringify
from api.integrations.registry import extension_registry

log = structlog.get_logger("agent.composer.tic-fetch")

_STALE_AFTER: Final = timedelta(days=7)
_INCOMPLETE_RETRY_AFTER: Final = timedelta(hours=1)

# The service the integration registers for it.
FETCH_COMPANY_PROFILE_SERVICE: Final = "fetchCompanyProfile"

# A caller with a person watching gives the 13 calls longer (10 s): at the default they were cut off in Accounted, and still paid for.
FETCH_TIMEOUT_MS: Final = 5_000

# The annual reports are read as of tic_snapshot_fetched_at by the gate on reopening a closed year
# (api.bookkeeping.fiscal_year_reopen), so a list carried into a fresh snapshot would hide a report registered since.
_NEVER_CARRIED: Final = frozenset({"financialReports", "financialReportsComplete"})

# Fetches nobody waits for any more; asyncio itself keeps no reference to a task.
_abandoned: Final[set[asyncio.Future[Any]]] = set()


@dataclass(frozen=True, slots=True)
class TicSnapshotResult:
  """The company's TIC snapshot and where it came from."""

  snapshot: dict[str, Any] | None
  source: Literal["cached", "fetched", "fallback"]
  # Why a fallback has no fresh profile: TIC has no company under the number ('not_found'), or it could not be asked
  # ('unavailable': TIC off, budget spent, timeout, upstream error, no org number).
  reason: Literal["not_found", "unavailable"] | None = None


def incomplete_sections_of(snapshot: Mapping[str, Any] | None) -> list[str]:
  """The sections a failed detail call left empty."""
  keys = (snapshot or {}).get("incompleteSections")
  return [key for key in keys if isinstance(key, str)] if isinstance(keys, list) else []


def _registration(snapshot: Mapping[str, Any]) -> str | None:
  number = snapshot.get("orgNumber")
  return number if isinstance(number, str) else None


def keep_last_known_sections(fresh: dict[str, Any], previous: Mapping[str, Any] | None) -> dict[str, Any]:
  """A fresh profile with the sections it could not fetch taken from the previous snapshot, where that one had them answered and
  non-empty: a refetch with the budget spent must not replace a known board with an empty one. What is not filled stays listed as
  incomplete. Nothing is taken from a snapshot of another firm, or of another registration of the same sole trader."""
  missing = incomplete_sections_of(fresh)
  if not missing or not previous or not same_registration(_registration(fresh), _registration(previous)):
    return fresh
  unanswered = {*_NEVER_CARRIED, *incomplete_sections_of(previous)}
  carried = [key for key in missing if key not in unanswered and previous.get(key) not in (None, [])]
  return {**fresh, **{key: previous[key] for key in carried}, "incompleteSections": [key for key in missing if key not in carried]}


# The caller's companies policies, as predicates on the user: a member reads the row, an owner or admin writes it.
_COMPANY = text("""
  SELECT c.org_number, c.tic_snapshot, c.tic_snapshot_fetched_at, s.org_number AS settings_org_number
    FROM companies c
    JOIN company_members m ON m.company_id = c.id AND m.user_id = CAST(:user_id AS uuid)
    LEFT JOIN company_settings s ON s.company_id = c.id
   WHERE c.id = CAST(:company_id AS uuid) AND c.archived_at IS NULL
""")
_PERSIST = text("""
  UPDATE companies SET tic_snapshot = CAST(:snapshot AS jsonb), tic_snapshot_fetched_at = :fetched_at
   WHERE id = CAST(:company_id AS uuid) AND EXISTS (
     SELECT 1 FROM company_members m WHERE m.company_id = companies.id AND m.user_id = CAST(:user_id AS uuid) AND m.role IN ('owner', 'admin')
   )
""")


async def ensure_tic_snapshot(
  session: AsyncSession,
  user_id: UUID | str,
  company_id: UUID | str,
  *,
  upgrade_v1: bool = False,
  timeout_ms: int = FETCH_TIMEOUT_MS,
  purpose: str | None = None,
  require_keys: Sequence[str] = (),
) -> TicSnapshotResult:
  """ensureTicSnapshot: the cached snapshot while it is fresh, else a live fetch stored on the company, else whatever is cached.

  `upgrade_v1` refetches a fresh snapshot from before TIC's v2, and `require_keys` one that lacks a key the caller reads. `purpose`
  is the share of the monthly TIC budget the fetch is charged to. A user who is not a member reads and fetches nothing; a member who
  may not change the company gets the profile without storing it."""
  ids = {"user_id": str(user_id), "company_id": str(company_id)}
  company = (await session.execute(_COMPANY, ids)).one_or_none()
  if company is None:
    return TicSnapshotResult(None, "fallback", "unavailable")

  cached: dict[str, Any] | None = company.tic_snapshot
  if cached is not None and not _refetch(cached, company.tic_snapshot_fetched_at, upgrade_v1, require_keys):
    return TicSnapshotResult(cached, "cached")

  # Some onboarding flows store the number on company_settings only.
  org_number = company.org_number or company.settings_org_number
  if not org_number:
    return TicSnapshotResult(cached, "fallback", "unavailable")
  outcome = await _fetch_profile(org_number, timeout_ms, purpose or "profile")
  if not isinstance(outcome, dict):
    return TicSnapshotResult(cached, "fallback", outcome)

  profile = keep_last_known_sections(outcome, cached)
  try:
    async with session.begin_nested():
      await session.execute(_PERSIST, {**ids, "snapshot": js_stringify(profile), "fetched_at": datetime.now(UTC)})
  except DBAPIError as error:
    # This request has its profile, but the next one pays for it again.
    log.warning("tic snapshot persist failed", error=error_message(error), companyId=str(company_id))
  return TicSnapshotResult(profile, "fetched")


def _refetch(cached: Mapping[str, Any], fetched_at: datetime | None, upgrade_v1: bool, require_keys: Sequence[str]) -> bool:
  max_age = _INCOMPLETE_RETRY_AFTER if incomplete_sections_of(cached) else _STALE_AFTER
  if fetched_at is None or datetime.now(UTC) - fetched_at > max_age:
    return True
  # TIC's v2 always writes `statuses`, if only as an empty list.
  return (upgrade_v1 and "statuses" not in cached) or any(key not in cached for key in require_keys)


async def _fetch_profile(org_number: str, timeout_ms: int, purpose: str) -> dict[str, Any] | Literal["not_found", "unavailable"]:
  service = next((found for ext in extension_registry.get_all() if callable(found := (ext.services or {}).get(FETCH_COMPANY_PROFILE_SERVICE))), None)
  if service is None:
    return "unavailable"
  try:
    fetch = asyncio.ensure_future(service(org_number, {"purpose": purpose}))
    done, _ = await asyncio.wait({fetch}, timeout=timeout_ms / 1000)
    if not done:
      # The Lens calls are paid for either way, and what they answer is cached for the next attempt.
      _abandoned.add(fetch)
      fetch.add_done_callback(_forget)
      log.warning("tic profile timed out", timeoutMs=timeout_ms)
      return "unavailable"
    return fetch.result() or "not_found"
  except Exception as error:
    # TIC not configured, its quota spent or an outage: an ordinary fallback.
    log.warning("tic profile fetch failed", error=error_message(error))
    return "unavailable"


def _forget(fetch: asyncio.Future[Any]) -> None:
  _abandoned.discard(fetch)
  if not fetch.cancelled():
    fetch.exception()
