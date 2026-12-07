"""Byrå team membership and the byrå cockpit overview (ports of src/lib/clients/fetch-client-overview.ts and
src/lib/byra/brand-access.ts, ported early by tenancy.api.01).

The overview runs a handful of grouped queries across all client companies (never N per company): the byrå team
membership, the client companies, their display names and the byrå's own customer numbers, unbooked transactions,
the documents of the open inbox items, open deadlines, the latest posted verifikat and, when asked for, the bank switch campaign
state and the attest queues (the clientNumber, bankSwitch and attest fields ported early by tenancy.delta.01, the rest at f55bc8614 by
tenancy.delta.06). The pure helpers are api.teams.aggregate.
"""

from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.companies.org_number import effective_org_number
from api.supplier_invoices import service as supplier_invoices
from api.teams import aggregate
from api.transactions import service as banking

log = create_logger("clients/fetch-client-overview")

type ByraRole = Literal["owner", "admin", "member"]


@dataclass(frozen=True, slots=True)
class ByraMembership:
  team_id: str
  team_name: str
  role: ByraRole


async def get_byra_membership(session: AsyncSession, user_id: UUID) -> ByraMembership | None:
  """The caller's byrå team membership, or None for non-byrå users. With several byrå teams the earliest-created
  membership wins.

  A failed read raises: it is not an answer that the caller has no byrå, so a cockpit page shows the error instead of
  sending a byrå member to the start page."""
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text("""
            SELECT tm.team_id::text AS team_id, tm.role, t.name
            FROM team_members tm JOIN teams t ON t.id = tm.team_id
            WHERE tm.user_id = :u AND t.kind = 'byra'
            ORDER BY tm.created_at ASC
            LIMIT 1
          """),
          {"u": user_id},
        )
      ).one_or_none()
  except SQLAlchemyError as error:
    log.error("byrå membership read failed", {"error": str(error)})  # noqa: TRY400 - log.error, as the TS logged it
    raise RuntimeError(f"byrå membership read failed: {error}") from error
  if row is None:
    return None
  role: ByraRole = row.role if row.role in ("owner", "admin") else "member"
  return ByraMembership(team_id=row.team_id, team_name=row.name or "", role=role)


@dataclass(frozen=True, slots=True)
class ByraBrandAccess:
  team_id: str
  error_response: JSONResponse | None


async def require_byra_brand_access(session: AsyncSession, user_id: UUID) -> ByraBrandAccess:
  """The caller's byrå team with an owner/admin role, or the 403 to return. brands has no write policy (rows are
  ops-managed), so this check is the authorization for every byrå brand write."""
  membership = await get_byra_membership(session, user_id)
  if membership is None:
    return ByraBrandAccess("", JSONResponse({"error": "Endast för byråteam."}, status_code=403))
  if membership.role not in ("owner", "admin"):
    return ByraBrandAccess(
      membership.team_id,
      JSONResponse({"error": "Endast ägare och administratörer kan ändra varumärket."}, status_code=403),
    )
  return ByraBrandAccess(membership.team_id, None)


@dataclass(frozen=True, slots=True)
class ClientOverview:
  team: dict[str, str]
  # The caller's role in the byrå team: gates the create action.
  role: ByraRole
  clients: list[dict[str, Any]] = field(default_factory=list)


async def fetch_client_overview(session: AsyncSession, user_id: UUID, *, include_attest: bool = False) -> ClientOverview | None:
  """The byrå cockpit aggregate: one urgency-sorted row per client company of the caller's byrå team (customer
  number, unbooked transactions, inbox documents, next deadline, last booked date, the bank switch state while the
  campaign is on, and with include_attest the attest queues); None for a non-byrå user. Read-only across the team's
  companies (team sync makes every byrå member a member of every client company)."""
  membership = await get_byra_membership(session, user_id)
  if membership is None:
    return None
  team = {"id": membership.team_id, "name": membership.team_name}
  companies = [
    {"id": str(r.id), "name": r.name, "org_number": r.org_number}
    for r in (
      await session.execute(
        text("""
          SELECT c.id, c.name, c.org_number FROM companies c
          WHERE c.team_id = CAST(:t AS uuid) AND c.archived_at IS NULL
            AND c.id IN (SELECT cm.company_id FROM company_members cm WHERE cm.user_id = :u)
          ORDER BY c.id
        """),
        {"t": membership.team_id, "u": user_id},
      )
    ).all()
  ]
  if not companies:
    return ClientOverview(team=team, role=membership.role, clients=[])
  return ClientOverview(
    team=team,
    role=membership.role,
    clients=await fetch_overview_rows_for_companies(session, companies, include_bank_switch=True, include_attest=include_attest),
  )


async def sv_comparator(session: AsyncSession, values: Any) -> Any:
  """localeCompare(..., 'sv') over these strings: their order under Postgres' ICU Swedish collation, as a cmp
  function (-1/0/1; strings that collate equal compare 0)."""
  distinct = sorted({str(v) for v in values})
  ranked = (
    (await session.execute(text('SELECT n FROM unnest(CAST(:names AS text[])) AS n ORDER BY n COLLATE "sv-SE-x-icu"'), {"names": distinct})).scalars().all()
  )
  rank = {name: i for i, name in enumerate(ranked)}
  return lambda a, b: (rank[a] > rank[b]) - (rank[a] < rank[b])


def campaign_on() -> bool:
  """switchCampaign().on, off while banking's switch campaign is still a PortStub (DECISIONS 2026-12-02
  tenancy.delta.01): the TS reads the environment and cannot fail, so the cockpit must not fail on the stub."""
  try:
    return bool(banking.switch_campaign()["on"])
  except PortStub:
    return False


async def fetch_overview_rows_for_companies(
  session: AsyncSession,
  companies: list[dict[str, Any]],
  *,
  include_deadlines: bool = False,
  include_bank_switch: bool = False,
  include_attest: bool = False,
) -> list[dict[str, Any]]:
  """One urgency-sorted overview row per given company (fetchOverviewRowsForCompanies). The caller owns the company
  list and its authorization: every id is queried as is. include_deadlines also returns each row's open deadlines
  (`deadlines`, earliest first, at most aggregate.DEADLINES_PER_COMPANY_CAP) for the portfolio kind filter;
  include_bank_switch each row's state in the bank switch campaign (`bankSwitch`) while the campaign is on (the byrå
  cockpit); include_attest each row's attest queues (`attest`, the byrå client list)."""
  if not companies:
    return []
  ids = [UUID(c["id"]) for c in companies]
  params = {"ids": ids}

  async def rows(sql: str) -> list[dict[str, Any]]:
    return [dict(r) for r in (await session.execute(text(sql), params)).mappings().all()]

  # Current display names and settings org numbers (companies.name can be stale).
  settings_by_company = {
    str(r["company_id"]): r for r in await rows("SELECT company_id, company_name, org_number FROM company_settings WHERE company_id = ANY(:ids)")
  }
  # The byrå's own customer number per client (crm#1279), read here so the cockpit and the portfolio doors carry it
  # alike. Best-effort: a failed read leaves the numbers empty rather than failing the whole overview.
  client_number_by_company: dict[str, str] = {}
  try:
    async with session.begin_nested():
      for r in await rows("SELECT id, byra_client_number FROM companies WHERE id = ANY(:ids)"):
        if r["byra_client_number"]:
          client_number_by_company[str(r["id"])] = r["byra_client_number"]
  except SQLAlchemyError as error:
    log.warn("client number lookup failed", {"error": str(error)})
    client_number_by_company = {}
  # Unbooked transactions: the canonical book_transaction predicate.
  unbooked = aggregate.count_by_company(
    {"company_id": str(r["company_id"])}
    for r in await rows("SELECT company_id FROM transactions WHERE company_id = ANY(:ids) AND is_business IS NULL AND is_ignored = false")
  )
  # The documents of the open inbox items, each once, as the worklist counts them (lib/documents/inbox-item-state.ts
  # isOpenInboxItem: nothing holds the item, Arkiv did not take it, and no verifikat that still books anything holds
  # its document). A document shared by several items counts for the item read last.
  inbox = aggregate.count_by_company(
    {"company_id": str(r["company_id"])}
    for r in await rows("""
      SELECT DISTINCT ON (i.document_id) i.company_id FROM invoice_inbox_items i
      LEFT JOIN document_attachments d ON d.id = i.document_id
      LEFT JOIN journal_entries je ON je.id = d.journal_entry_id
      WHERE i.company_id = ANY(:ids) AND i.document_id IS NOT NULL AND i.created_supplier_invoice_id IS NULL
        AND i.created_journal_entry_id IS NULL AND i.matched_transaction_id IS NULL AND i.routed_to_arkiv_at IS NULL
        AND NOT (d.journal_entry_id IS NOT NULL AND (je.status IS NULL OR je.status NOT IN ('reversed', 'cancelled')))
      ORDER BY i.document_id, i.id DESC
    """)
  )
  # Open deadlines (lib/deadlines/open.ts: not completed, not dismissed), then the earliest per company with the
  # 14-day ACTION_NEEDED semantics.
  open_deadlines = [
    {**r, "company_id": str(r["company_id"]), "due_date": r["due_date"].isoformat()}
    for r in await rows("""
      SELECT company_id, title, due_date, tax_deadline_type, status FROM deadlines
      WHERE company_id = ANY(:ids) AND is_completed = false AND dismissed_at IS NULL
        AND status IN ('upcoming', 'action_needed', 'in_progress', 'overdue')
      ORDER BY id
    """)
  ]
  next_deadline = aggregate.pick_next_deadlines(open_deadlines)
  deadlines_by_company = (
    aggregate.group_deadlines_by_company(open_deadlines, await sv_comparator(session, (d["title"] for d in open_deadlines))) if include_deadlines else None
  )
  # Latest posted verifikat date per company.
  last_booked = {
    str(r["company_id"]): r["entry_date"].isoformat()
    for r in await rows(
      "SELECT company_id, max(entry_date) AS entry_date FROM journal_entries WHERE company_id = ANY(:ids) AND status = 'posted' GROUP BY company_id"
    )
  }

  company_ids = [c["id"] for c in companies]
  # The bank connection switch campaign, when it is on. Best-effort: a failed read leaves the column empty.
  switch_states: dict[str, dict[str, Any]] | None = None
  if include_bank_switch and campaign_on():
    try:
      async with session.begin_nested():
        switch_states = await banking.switch_states_for_companies(session, company_ids)
    except Exception:
      switch_states = None
  # The attest queues, the same definition as the client company's own Att göra row. Best-effort, like the bank
  # switch column: a failed read leaves the columns empty.
  attest_queues: dict[str, dict[str, Any]] | None = None
  if include_attest:
    try:
      async with session.begin_nested():
        attest_queues = await supplier_invoices.load_attest_queues(session, company_ids, today_iso_stockholm())
    except Exception as error:
      log.warn("attest queues lookup failed", {"error": str(error)})
      attest_queues = None

  overview: list[dict[str, Any]] = []
  for company in companies:
    settings = settings_by_company.get(company["id"])
    overview.append(
      {
        "companyId": company["id"],
        "name": (settings or {}).get("company_name") or company["name"],
        "orgNumber": effective_org_number((settings or {}).get("org_number"), company["org_number"]),
        "clientNumber": client_number_by_company.get(company["id"]),
        "unbookedCount": unbooked.get(company["id"], 0),
        "inboxCount": inbox.get(company["id"], 0),
        "nextDeadline": next_deadline.get(company["id"]),
        "lastBookedDate": last_booked.get(company["id"]),
      }
    )
    if deadlines_by_company is not None:
      overview[-1]["deadlines"] = deadlines_by_company.get(company["id"], [])
    if switch_states is not None:
      overview[-1]["bankSwitch"] = aggregate.client_bank_switch_from(switch_states.get(company["id"]))
    if attest_queues is not None:
      overview[-1]["attest"] = attest_queues.get(company["id"])

  # localeCompare(..., 'sv'): the names' order under ICU's Swedish collation.
  return aggregate.sort_client_rows(overview, await sv_comparator(session, (row["name"] for row in overview)))
