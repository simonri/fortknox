"""On-demand Bolagsuppgifter refresh from the settings Företag panel (port of src/lib/company/tic-refresh.ts, the
refreshCompanyProfileAction server action).

The panel normally shows the cached `companies.tic_snapshot`. This lets the user (re)fetch it live by submitting an
org number / personnummer: the path that recovers a company whose cached snapshot is missing or wrong.

The number obeys the settings rule (api.companies.org_number_rule): a company without a valid number fills it in here
(both stored copies); a company that has one fetches with that number and no other. `tic_snapshot_fetched_at` is then
cleared to force ensure_tic_snapshot past its 7-day cache, which does the live fetch and write.

Like tenancy.api.03's server actions this is a service returning the action's result shape (error *codes*, translated
by the caller); POST /company/profile/refresh serves it. Accounted's writes were RLS-scoped: the companies UPDATE
policy (user_is_company_admin) silently matched no row for anyone but an owner or admin of the company, so the
companies UPDATE carries that predicate for the explicit user; the settings fill-in goes through
write_company_settings, which refuses a member (persist_failed). ensureTicSnapshot's companies read went through the
same RLS-scoped client, so a non-member (or a member of an archived company: user_company_ids) got no row, a
'fallback' result and not_found; the membership check below answers not_found before the fetch, so no live TIC lookup
runs on another tenant's org number. revalidatePath has no counterpart.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service as agent
from api.common.invariants.org_number import normalize_org_number
from api.companies.org_number_rule import OrgNumberRefusalCode, decide_org_number_change
from api.companies.settings_writer import write_company_settings
from api.company_lookup.service import read_tic_purpose_spent

type RefreshCompanyProfileError = Literal[
  "unauthorized",
  "org_number_invalid",
  "org_number_locked",
  "org_number_personnummer_required",
  "org_number_legal_entity_required",
  "persist_failed",
  "not_found",
  "paused",
  "unavailable",
]

_REFUSAL_ERRORS: dict[OrgNumberRefusalCode, RefreshCompanyProfileError] = {
  "SETTINGS_ORG_NUMBER_LOCKED": "org_number_locked",
  "SETTINGS_ORG_NUMBER_INVALID": "org_number_invalid",
  "SETTINGS_ORG_NUMBER_PERSONNUMMER_REQUIRED": "org_number_personnummer_required",
  "SETTINGS_ORG_NUMBER_LEGAL_ENTITY_REQUIRED": "org_number_legal_entity_required",
}

# The user is watching a spinner: give the ~7-13 call Lens fan-out room to finish (a 5 s budget aborted every fetch
# during Accounted's May quota incident).
REFRESH_TIMEOUT_MS = 10_000

_SETTINGS_NUMBER = "SELECT org_number, entity_type FROM company_settings WHERE company_id = CAST(:c AS uuid)"
_COMPANY_NUMBER = "SELECT org_number, entity_type FROM companies WHERE id = CAST(:c AS uuid)"

_IS_ADMIN = """
  EXISTS (
    SELECT 1 FROM company_members cm
    WHERE cm.company_id = CAST(:c AS uuid) AND cm.user_id = CAST(:u AS uuid) AND cm.role IN ('owner', 'admin')
  )
"""

# The companies SELECT policy's caller_is_company_member for the explicit user (user_company_ids: archived companies
# excluded).
_IS_MEMBER = """
  SELECT EXISTS (
    SELECT 1 FROM company_members cm JOIN companies c ON c.id = cm.company_id
    WHERE cm.company_id = CAST(:c AS uuid) AND cm.user_id = CAST(:u AS uuid) AND c.archived_at IS NULL
  )
"""


@dataclass(frozen=True, slots=True)
class RefreshCompanyProfileResult:
  ok: bool = False
  snapshot: dict[str, Any] | None = None
  fetched_at: str | None = None
  # The day fetching from Bolagsverket works again (YYYY-MM-DD), when this cycle's fetches are spent: set with error
  # 'paused', and on a success whose snapshot still has incomplete sections.
  resumes_on: str | None = None
  error: RefreshCompanyProfileError | None = None

  def to_wire(self) -> dict[str, Any]:
    """The action's result: {ok: true, snapshot, fetchedAt, resumesOn?} or {error, resumesOn?}."""
    resumes = {"resumesOn": self.resumes_on} if self.resumes_on else {}
    if self.error is not None:
      return {"error": self.error, **resumes}
    return {"ok": True, "snapshot": self.snapshot, "fetchedAt": self.fetched_at, **resumes}


def _incomplete_sections_of(snapshot: dict[str, Any] | None) -> list[str]:
  """incompleteSectionsOf (lib/agent/composer/tic-fetch.ts, agent's): the sections a partial profile still lacks."""
  keys = snapshot.get("incompleteSections") if isinstance(snapshot, dict) else None
  return [k for k in keys if isinstance(k, str)] if isinstance(keys, list) else []


def _budget_field(budget: Any, name: str) -> Any:
  return budget.get(name) if isinstance(budget, dict) else getattr(budget, name, None)


def _js_iso(value: datetime) -> str:
  return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


async def refresh_company_profile(
  session: AsyncSession, user_id: UUID | str | None, company_id: UUID | str, org_number_raw: str
) -> RefreshCompanyProfileResult:
  """Fetch the company profile live under the settings rule for the org number. Malformed input is refused at the
  boundary rather than stored where it would later break SIE/SRU exports; a TIC miss or outage leaves the existing
  snapshot untouched, and only a real miss says not_found."""
  if user_id is None:
    return RefreshCompanyProfileResult(error="unauthorized")

  params = {"c": str(company_id), "u": str(user_id)}
  # The reads went through the caller's RLS-scoped client: a non-member read neither row.
  try:
    async with session.begin_nested():
      settings = company = None
      if (await session.execute(text(_IS_MEMBER), params)).scalar_one():
        settings = (await session.execute(text(_SETTINGS_NUMBER), params)).mappings().one_or_none()
        company = (await session.execute(text(_COMPANY_NUMBER), params)).mappings().one_or_none()
  except SQLAlchemyError:
    return RefreshCompanyProfileResult(error="persist_failed")
  change = decide_org_number_change(
    incoming=org_number_raw,
    stored_settings=settings["org_number"] if settings is not None else None,
    stored_company=company["org_number"] if company is not None else None,
    entity_type=(settings["entity_type"] if settings is not None else None) or (company["entity_type"] if company is not None else None),
  )
  if change.kind == "refused" and change.code is not None:
    return RefreshCompanyProfileResult(error=_REFUSAL_ERRORS[change.code])
  # Unchanged: the typed number is the stored one, which must itself be valid to fetch with.
  org_number = change.value if change.kind == "fill" else normalize_org_number(org_number_raw)
  if not org_number:
    return RefreshCompanyProfileResult(error="org_number_invalid")

  # Force staleness so ensure_tic_snapshot re-fetches instead of returning the poisoned cache. The TIC fetch reads the
  # company row, so it gets the number too unless it already holds a valid one (never replaced).
  keep_stored_number = normalize_org_number(company["org_number"] if company is not None else None) is not None
  try:
    async with session.begin_nested():
      if keep_stored_number:
        await session.execute(text(f"UPDATE companies SET tic_snapshot_fetched_at = NULL WHERE id = CAST(:c AS uuid) AND {_IS_ADMIN}"), params)
      else:
        await session.execute(
          text(f"UPDATE companies SET tic_snapshot_fetched_at = NULL, org_number = :org WHERE id = CAST(:c AS uuid) AND {_IS_ADMIN}"),
          {**params, "org": org_number},
        )
  except SQLAlchemyError:
    return RefreshCompanyProfileResult(error="persist_failed")

  # A fill-in goes to the settings copy too: it leads for the form and every bank call, and its audit trigger records
  # the change (who, when, old, new).
  if change.kind == "fill" and change.value is not None:
    saved = await write_company_settings(session, UUID(str(user_id)), UUID(str(company_id)), {"org_number": change.value})
    if not saved.ok:
      return RefreshCompanyProfileResult(error="persist_failed")

  # ensureTicSnapshot's RLS-scoped companies read found no row for a non-member: 'fallback', hence not_found.
  if not (await session.execute(text(_IS_MEMBER), params)).scalar_one():
    return RefreshCompanyProfileResult(error="not_found")

  result = await agent.ensure_tic_snapshot(session, user_id, company_id, timeout_ms=REFRESH_TIMEOUT_MS, purpose="refresh")

  # 'fetched' = a fresh live fetch was persisted. 'fallback' = TIC returned nothing / errored: surface it and leave
  # the existing snapshot untouched rather than blanking a good panel on a transient outage. Only a real miss says
  # "not found"; a fetch that could not run says when it can.
  if result.source != "fetched" or result.snapshot is None:
    if getattr(result, "reason", None) == "not_found":
      return RefreshCompanyProfileResult(error="not_found")
    budget = await read_tic_purpose_spent("refresh")
    if budget is not None and _budget_field(budget, "spent"):
      return RefreshCompanyProfileResult(error="paused", resumes_on=_budget_field(budget, "resumesOn"))
    return RefreshCompanyProfileResult(error="unavailable")

  resumes_on: str | None = None
  if _incomplete_sections_of(result.snapshot):
    budget = await read_tic_purpose_spent("refresh")
    if budget is not None and _budget_field(budget, "spent"):
      resumes_on = _budget_field(budget, "resumesOn")

  return RefreshCompanyProfileResult(ok=True, snapshot=result.snapshot, fetched_at=_js_iso(datetime.now(UTC)), resumes_on=resumes_on)
