"""On-demand Bolagsuppgifter refresh from the settings Företag panel (port of src/lib/company/tic-refresh.ts, the
refreshCompanyProfileAction server action).

The panel normally shows the cached `companies.tic_snapshot`. This lets the user (re)fetch it live by submitting an
org number / personnummer: the path that recovers a company whose cached snapshot is missing or wrong. The
(normalized) number is persisted and `tic_snapshot_fetched_at` cleared to force ensure_tic_snapshot past its 7-day
cache, which then does the live fetch and write.

Like tenancy.api.03's server actions this is a service returning the action's result shape (error *codes*, translated
by the caller); the web chunk porting CompanyProfileSection adds the endpoint. Accounted's writes were RLS-scoped:
the companies and company_settings UPDATE policies (user_is_company_admin) silently matched no row for anyone but an
owner or admin of the company. The UPDATEs below carry that predicate for the explicit user, so a member, viewer or
non-member changes nothing, exactly as before. ensureTicSnapshot's companies read went through the same RLS-scoped
client, so a non-member (or a member of an archived company: user_company_ids) got no row, a 'fallback' result and
not_found; the membership check below answers not_found before the fetch, so no live TIC lookup runs on another
tenant's org number. The cookie/origin self-fetch and revalidatePath have no counterpart.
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

type RefreshCompanyProfileError = Literal["unauthorized", "org_number_invalid", "persist_failed", "not_found"]

# The user is watching a spinner: give the ~7-13 call Lens fan-out room to finish (a 5 s budget aborted every fetch
# during Accounted's May quota incident).
REFRESH_TIMEOUT_MS = 10_000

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
  error: RefreshCompanyProfileError | None = None

  def to_wire(self) -> dict[str, Any]:
    """The action's result: {ok: true, snapshot, fetchedAt} or {error}."""
    if self.error is not None:
      return {"error": self.error}
    return {"ok": True, "snapshot": self.snapshot, "fetchedAt": self.fetched_at}


def _js_iso(value: datetime) -> str:
  return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


async def refresh_company_profile(
  session: AsyncSession, user_id: UUID | str | None, company_id: UUID | str, org_number_raw: str
) -> RefreshCompanyProfileResult:
  """Persist the corrected org number and fetch the company profile live. A malformed number is refused at the
  boundary (it would later break SIE/SRU exports); a TIC miss or outage leaves the existing snapshot untouched."""
  if user_id is None:
    return RefreshCompanyProfileResult(error="unauthorized")

  cleaned = normalize_org_number(org_number_raw)
  if not cleaned:
    return RefreshCompanyProfileResult(error="org_number_invalid")

  params = {"c": str(company_id), "u": str(user_id), "org": cleaned}
  try:
    async with session.begin_nested():
      await session.execute(text(f"UPDATE companies SET org_number = :org, tic_snapshot_fetched_at = NULL WHERE id = CAST(:c AS uuid) AND {_IS_ADMIN}"), params)
  except SQLAlchemyError:
    return RefreshCompanyProfileResult(error="persist_failed")

  # Keep the settings form (which reads company_settings.org_number) in sync, best-effort; the TIC fetch reads
  # companies.org_number, updated above.
  try:
    async with session.begin_nested():
      await session.execute(text(f"UPDATE company_settings SET org_number = :org WHERE company_id = CAST(:c AS uuid) AND {_IS_ADMIN}"), params)
  except SQLAlchemyError:
    pass

  # ensureTicSnapshot's RLS-scoped companies read found no row for a non-member: 'fallback', hence not_found.
  if not (await session.execute(text(_IS_MEMBER), params)).scalar_one():
    return RefreshCompanyProfileResult(error="not_found")

  result = await agent.ensure_tic_snapshot(session, user_id, company_id, timeout_ms=REFRESH_TIMEOUT_MS)

  # 'fetched' = a fresh live fetch was persisted; anything else surfaces as not_found rather than blanking a good
  # panel on a transient outage.
  if result.source != "fetched" or result.snapshot is None:
    return RefreshCompanyProfileResult(error="not_found")

  return RefreshCompanyProfileResult(ok=True, snapshot=result.snapshot, fetched_at=_js_iso(datetime.now(UTC)))
