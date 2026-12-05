"""Cross-company portfolio reads (ports of src/lib/portfolio/scope-utils.ts, scope.ts and overview.ts, ported early by
tenancy.api.02, and of the handler of src/app/api/v1/portfolio/overview/route.ts).

The company scope is ALWAYS intersected with the caller's non-archived memberships: that intersection is the
authorization boundary for a static route with no URL company, so nothing downstream queries a company id that did
not come out of resolve_company_scope. The per-company numbers are the byrå cockpit's
(api.teams.byra.fetch_overview_rows_for_companies), filtered by apply_overview_filters.

The v1 door (`withApiV1`: API-key auth, the companies:read scope, the v1 envelopes, the registry entry) is the
public_api module's; handle_portfolio_overview is the handler it wraps, and the v1 envelope helpers are its stubs.
"""

import functools
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.invoicer_role import is_invoicer_role
from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.invariants.uuid import is_uuid
from api.common.logger import create_logger
from api.common.zod import OMIT, RefineCtx, ZCoerceInt, ZodModel, ZodValidationError, ZString, gte, js_trim, lte, parse, zod_refine
from api.companies.active_company import resolve_dormant_company_ids
from api.public_v1 import service as public_v1
from api.teams import byra

log = create_logger("portfolio/scope")

# ── scope-utils.ts ───────────────────────────────────────────────────────────────────────────────────────────


def normalize_company_id(raw: str) -> str | None:
  """Lower-cased UUID for map lookups; None when the value is not UUID-shaped."""
  value = js_trim(raw)
  return value.lower() if is_uuid(value) else None


def select_explicit_companies(requested: list[str], accessible: dict[str, Any]) -> tuple[list[Any], list[str]]:
  """Explicit selection: the caller's order, repeats dropped, every id that is not an accessible company in
  `unresolved` (malformed ones included); empty fragments are skipped."""
  selected: list[Any] = []
  unresolved: list[str] = []
  seen: set[str] = set()
  for raw in requested:
    trimmed = js_trim(raw)
    if not trimmed:
      continue
    key = normalize_company_id(trimmed) or trimmed
    if key in seen:
      continue
    seen.add(key)
    hit = accessible.get(key)
    if hit is not None:
      selected.append(hit)
    else:
      unresolved.append(trimmed)
  return selected, unresolved


def exclude_companies(companies: list[Any], exclude: list[str] | None) -> list[Any]:
  """The companies minus the excluded ids (case-insensitive on the UUID)."""
  if not exclude:
    return list(companies)
  drop = {js_trim(i).lower() for i in exclude}
  return [c for c in companies if c.company_id.lower() not in drop]


async def sort_companies_by_name(session: AsyncSession, companies: list[Any]) -> list[Any]:
  """A sorted copy: by name with Swedish collation (Å Ä Ö after Z), ties broken on the id
  (name.localeCompare(..., 'sv') || companyId.localeCompare(...); the collation is Postgres' ICU sv-SE)."""
  if not companies:
    return []
  compare = await byra.sv_comparator(session, [c.name for c in companies] + [c.company_id for c in companies])

  def by_name(a: Any, b: Any) -> int:
    return compare(a.name, b.name) or compare(a.company_id, b.company_id)

  return sorted(companies, key=functools.cmp_to_key(by_name))


@dataclass(frozen=True, slots=True)
class CappedCompanies:
  companies: list[Any]
  truncated: bool
  remaining_company_ids: list[str]


def cap_companies(companies: list[Any], maximum: int) -> CappedCompanies:
  """The first `maximum` companies, and the ids beyond the cap."""
  if len(companies) <= maximum:
    return CappedCompanies(list(companies), False, [])
  return CappedCompanies(companies[:maximum], True, [c.company_id for c in companies[maximum:]])


# ── scope.ts ─────────────────────────────────────────────────────────────────────────────────────────────────

type CompanyScopeSelector = Literal["all", "team"] | list[str]

SCOPE_MAX_COMPANIES = 25


@dataclass(frozen=True, slots=True)
class ScopedCompany:
  company_id: str
  # Display name: company_settings.company_name, else companies.name.
  name: str
  org_number: str | None
  entity_type: str | None
  role: str
  # companies.team_id: the team the company hangs on (personal or byrå).
  team_id: str | None


@dataclass(frozen=True, slots=True)
class ResolvedCompanyScope:
  # At most SCOPE_MAX_COMPANIES, by name (sv) unless explicit ids were given (their order kept).
  companies: list[ScopedCompany]
  truncated: bool
  remaining_company_ids: list[str]
  # Explicit ids that are not an accessible non-archived membership.
  unresolved: list[str]
  # Selected companies paused for this user by the multi-user seat gate (non-owner in a frozen company). Never in
  # `companies`; empty while the gate is off.
  dormant: list[str] = field(default_factory=list)
  # The caller's byrå team, when they have one.
  team: dict[str, str] | None = None


async def _display_names(session: AsyncSession, company_ids: list[str]) -> dict[str, str]:
  """Current display names (companies.name is never updated after onboarding); a failed lookup degrades to
  companies.name with a warning."""
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text("SELECT company_id::text AS company_id, company_name FROM company_settings WHERE company_id = ANY(CAST(:ids AS uuid[]))"),
          {"ids": company_ids},
        )
      ).all()
  except SQLAlchemyError as e:
    log.warn("portfolio scope display-name lookup failed", {"error": str(e)})
    return {}
  # Truthiness, so an empty string falls through to companies.name.
  return {r.company_id: r.company_name for r in rows if r.company_name}


async def resolve_company_scope(
  session: AsyncSession, user_id: Any, *, companies: CompanyScopeSelector = "all", exclude: list[str] | None = None, restrict_to: list[str] | None = None
) -> ResolvedCompanyScope:
  """The membership-checked, capped company list of a cross-company read. `restrict_to` (an API key's company
  allowlist) narrows the memberships before any selector; never widens them."""
  # JS truthiness: an empty allowlist ([]) is an allowlist that admits nothing.
  restrict = {i.lower() for i in restrict_to} if restrict_to is not None else None
  memberships = (
    await session.execute(
      text("""
        SELECT cm.role, c.id::text AS id, c.name, c.org_number, c.entity_type, c.archived_at, c.team_id::text AS team_id
        FROM company_members cm JOIN companies c ON c.id = cm.company_id
        WHERE cm.user_id = :u ORDER BY cm.id
      """),
      {"u": user_id},
    )
  ).all()
  accessible: dict[str, ScopedCompany] = {}
  for m in memberships:
    if m.archived_at is not None:
      continue
    if restrict is not None and m.id.lower() not in restrict:
      continue
    # A portfolio read spans the books (bank, deadlines, the ledger): an invoicing-only membership never enters it.
    if is_invoicer_role(m.role):
      continue
    accessible[m.id.lower()] = ScopedCompany(company_id=m.id, name=m.name, org_number=m.org_number, entity_type=m.entity_type, role=m.role, team_id=m.team_id)

  byra_membership = await byra.get_byra_membership(session, user_id)
  team = {"id": byra_membership.team_id, "name": byra_membership.team_name} if byra_membership is not None else None

  unresolved: list[str] = []
  explicit = isinstance(companies, list)
  if isinstance(companies, list):
    selected, unresolved = select_explicit_companies(companies, accessible)
  elif companies == "team":
    selected = [c for c in accessible.values() if c.team_id == byra_membership.team_id] if byra_membership is not None else []
  else:
    selected = list(accessible.values())

  selected = exclude_companies(selected, exclude)

  # Seat gate, before names and the cap so a paused company takes no slot. Owners are exempt; no read at all while
  # the gate is off.
  dormant_ids = await resolve_dormant_company_ids(session, [{"company_id": c.company_id, "role": c.role} for c in selected])
  dormant = [c.company_id for c in selected if c.company_id in dormant_ids]
  if dormant:
    selected = [c for c in selected if c.company_id not in dormant_ids]

  if selected:
    names = await _display_names(session, [c.company_id for c in selected])
    selected = [
      ScopedCompany(c.company_id, names[c.company_id], c.org_number, c.entity_type, c.role, c.team_id) if c.company_id in names else c for c in selected
    ]
  if not explicit and selected:
    selected = await sort_companies_by_name(session, selected)

  capped = cap_companies(selected, SCOPE_MAX_COMPANIES)
  return ResolvedCompanyScope(
    companies=capped.companies,
    truncated=capped.truncated,
    remaining_company_ids=capped.remaining_company_ids,
    unresolved=unresolved,
    dormant=dormant,
    team=team,
  )


# ── overview.ts ──────────────────────────────────────────────────────────────────────────────────────────────

DEADLINE_KIND_FILTERS = ("vat", "agi", "f_skatt", "inkomstdeklaration", "arsredovisning", "any")
type DeadlineKindFilter = Literal["vat", "agi", "f_skatt", "inkomstdeklaration", "arsredovisning", "any"]

# The deadlines.tax_deadline_type values each kind covers; 'any' is every non-null type (custom deadlines carry null).
DEADLINE_KIND_TYPES: dict[str, tuple[str, ...]] = {
  "vat": ("moms_monthly", "moms_quarterly", "moms_yearly", "oss_quarterly", "ioss_monthly"),
  "agi": ("arbetsgivardeklaration",),
  "f_skatt": ("f_skatt", "skatteinbetalning"),
  "inkomstdeklaration": ("inkomstdeklaration_ef", "inkomstdeklaration_ab", "inkomstdeklaration_ideell_forening"),
  "arsredovisning": ("arsredovisning", "arsstamma"),
}


@dataclass(frozen=True, slots=True)
class PortfolioOverviewFilters:
  deadline_kind: str | None = None
  deadline_within_days: int | None = None
  min_unbooked: int | None = None
  min_inbox: int | None = None


def deadline_matches_kind(tax_deadline_type: str | None, kind: str) -> bool:
  if tax_deadline_type is None:
    return False
  if kind == "any":
    return True
  return tax_deadline_type in DEADLINE_KIND_TYPES[kind]


def pick_deadline_for_filter(row: dict[str, Any], kind: str | None) -> dict[str, Any] | None:
  """The earliest open deadline of the kind, or the row's next deadline (any kind) when no kind was asked for."""
  if kind is None:
    return row.get("nextDeadline")
  candidates = row.get("deadlines")
  if candidates is None:
    candidates = [row["nextDeadline"]] if row.get("nextDeadline") else []
  earliest: dict[str, Any] | None = None
  for deadline in candidates:
    if not deadline_matches_kind(deadline["taxDeadlineType"], kind):
      continue
    if earliest is None or deadline["dueDate"] < earliest["dueDate"]:
      earliest = deadline
  return earliest


def apply_overview_filters(rows: list[dict[str, Any]], filters: PortfolioOverviewFilters, today: str | None = None) -> list[dict[str, Any]]:
  """The rows passing the filters, order kept. `today` (ISO) defaults to the Swedish calendar day."""
  today = today or today_iso_stockholm()
  has_deadline_filter = filters.deadline_kind is not None or filters.deadline_within_days is not None
  due_on_or_before = add_days_iso(today, filters.deadline_within_days) if filters.deadline_within_days is not None else None

  def keep(row: dict[str, Any]) -> bool:
    if filters.min_unbooked is not None and row["unbookedCount"] < filters.min_unbooked:
      return False
    if filters.min_inbox is not None and row["inboxCount"] < filters.min_inbox:
      return False
    if not has_deadline_filter:
      return True
    deadline = pick_deadline_for_filter(row, filters.deadline_kind)
    if deadline is None:
      return False
    return not (due_on_or_before is not None and deadline["dueDate"] > due_on_or_before)

  return [row for row in rows if keep(row)]


def summarize_overview(scope_size: int, rows: list[dict[str, Any]]) -> dict[str, int]:
  summary = {"companies": scope_size, "matched": len(rows), "unbooked_total": 0, "inbox_total": 0, "overdue": 0, "action_needed": 0}
  for row in rows:
    summary["unbooked_total"] += row["unbookedCount"]
    summary["inbox_total"] += row["inboxCount"]
    urgency = (row.get("nextDeadline") or {}).get("urgency")
    if urgency == "overdue":
      summary["overdue"] += 1
    elif urgency == "action_needed":
      summary["action_needed"] += 1
  return summary


@dataclass(frozen=True, slots=True)
class PortfolioOverview:
  team: dict[str, str] | None
  summary: dict[str, int]
  # After the filters, urgency-sorted; each row a cockpit row plus role, teamId and entityType.
  companies: list[dict[str, Any]] = field(default_factory=list)


async def fetch_portfolio_overview(session: AsyncSession, scope: ResolvedCompanyScope, filters: PortfolioOverviewFilters) -> PortfolioOverview:
  """The overview for a resolved scope; queries exactly the scope's ids."""
  if not scope.companies:
    return PortfolioOverview(team=scope.team, summary=summarize_overview(0, []), companies=[])
  rows = await byra.fetch_overview_rows_for_companies(
    session, [{"id": c.company_id, "name": c.name, "org_number": c.org_number} for c in scope.companies], include_deadlines=True
  )
  by_id = {c.company_id: c for c in scope.companies}
  merged = [
    {**row, "role": by_id[row["companyId"]].role, "teamId": by_id[row["companyId"]].team_id, "entityType": by_id[row["companyId"]].entity_type}
    for row in rows
    if row["companyId"] in by_id
  ]
  companies = apply_overview_filters(merged, filters)
  return PortfolioOverview(team=scope.team, summary=summarize_overview(len(scope.companies), companies), companies=companies)


# ── GET /api/v1/portfolio/overview (the handler) ────────────────────────────────────────────────────────────


class PortfolioOverviewQuery(ZodModel):
  # Comma-separated company ids to read, in this order. Omitted: every company the key can access.
  companies: ZString = OMIT
  # true: only the companies on the key user's byrå team. Cannot be combined with companies.
  team: Literal["true", "false"] = OMIT
  # Comma-separated company ids to leave out.
  exclude: ZString = OMIT
  deadline_kind: DeadlineKindFilter = OMIT
  deadline_within_days: Annotated[ZCoerceInt, gte(1), lte(365)] = OMIT
  min_unbooked: Annotated[ZCoerceInt, gte(0)] = OMIT
  min_inbox: Annotated[ZCoerceInt, gte(0)] = OMIT

  @zod_refine
  def _refine(self) -> "PortfolioOverviewQuery":
    ctx = RefineCtx()
    if "companies" in self.model_fields_set and "team" in self.model_fields_set and self.team == "true":
      ctx.add("team=true cannot be combined with an explicit companies list", ["team"])
    ctx.done()
    return self


QUERY_KEYS = ("companies", "team", "exclude", "deadline_kind", "deadline_within_days", "min_unbooked", "min_inbox")


def split_ids(raw: str | None) -> list[str]:
  """ "a, b,,c" to ['a', 'b', 'c']: trimmed, empty fragments dropped."""
  if not raw:
    return []
  return [t for t in (js_trim(i) for i in raw.split(",")) if t]


@dataclass(frozen=True, slots=True)
class ParsedPortfolioQuery:
  selector: CompanyScopeSelector
  exclude: list[str]
  filters: PortfolioOverviewFilters


def parse_portfolio_query(params: Any) -> ParsedPortfolioQuery | ZodValidationError | list[dict[str, Any]]:
  """The query string as the handler reads it: a ZodValidationError for a schema failure, a list of
  `{path, message}` issues for malformed company ids (a client bug, so a 400), or the parsed selector and filters."""
  raw = {key: params.get(key) for key in QUERY_KEYS if params.get(key) is not None}
  try:
    query = parse(PortfolioOverviewQuery, raw)
  except ZodValidationError as e:
    return e
  given = query.model_fields_set
  company_ids = split_ids(query.companies if "companies" in given else None)
  exclude_ids = split_ids(query.exclude if "exclude" in given else None)
  malformed = [{"path": ["companies"], "message": f"Not a company id (UUID expected): {i}"} for i in company_ids if not is_uuid(i)] + [
    {"path": ["exclude"], "message": f"Not a company id (UUID expected): {i}"} for i in exclude_ids if not is_uuid(i)
  ]
  if malformed:
    return malformed
  selector: CompanyScopeSelector = company_ids if "companies" in given else ("team" if query.team == "true" and "team" in given else "all")
  filters = PortfolioOverviewFilters(
    deadline_kind=query.deadline_kind if "deadline_kind" in given else None,
    deadline_within_days=int(query.deadline_within_days) if "deadline_within_days" in given else None,
    min_unbooked=int(query.min_unbooked) if "min_unbooked" in given else None,
    min_inbox=int(query.min_inbox) if "min_inbox" in given else None,
  )
  return ParsedPortfolioQuery(selector=selector, exclude=exclude_ids, filters=filters)


def _portfolio_deadline_to_wire(deadline: dict[str, Any]) -> dict[str, Any]:
  return {"title": deadline["title"], "due_date": deadline["dueDate"], "tax_deadline_type": deadline["taxDeadlineType"], "urgency": deadline["urgency"]}


def portfolio_row_to_wire(row: dict[str, Any]) -> dict[str, Any]:
  """One overview row on the wire (snake_case): the v1 portfolio endpoint and the MCP client_overview tool return this
  same shape, deadlines[] included, so a deadline_kind filter shows the deadline that matched on both doors
  (next_deadline is the earliest of any kind)."""
  return {
    "company_id": row["companyId"],
    "name": row["name"],
    "org_number": row["orgNumber"],
    "client_number": row.get("clientNumber"),
    "entity_type": row["entityType"],
    "role": row["role"],
    "team_id": row["teamId"],
    "unbooked_count": row["unbookedCount"],
    "inbox_count": row["inboxCount"],
    "next_deadline": _portfolio_deadline_to_wire(row["nextDeadline"]) if row.get("nextDeadline") else None,
    "last_booked_date": row["lastBookedDate"],
    "deadlines": [_portfolio_deadline_to_wire(d) for d in row.get("deadlines") or []],
  }


async def portfolio_overview_data(session: AsyncSession, user_id: Any, parsed: ParsedPortfolioQuery, allowed_company_ids: list[str] | None) -> dict[str, Any]:
  """The v1 response's `data`: team, scope, summary and the snake_case company rows."""
  scope_kwargs: dict[str, Any] = {"companies": parsed.selector}
  if parsed.exclude:
    scope_kwargs["exclude"] = parsed.exclude
  # Per-key company allowlist: a restricted key never sees a company it was not issued for.
  if allowed_company_ids is not None:
    scope_kwargs["restrict_to"] = allowed_company_ids
  scope = await resolve_company_scope(session, user_id, **scope_kwargs)
  overview = await fetch_portfolio_overview(session, scope, parsed.filters)
  return {
    "team": overview.team,
    "scope": {"truncated": scope.truncated, "remaining_company_ids": scope.remaining_company_ids, "unresolved": scope.unresolved, "dormant": scope.dormant},
    "summary": overview.summary,
    "companies": [portfolio_row_to_wire(row) for row in overview.companies],
  }


async def handle_portfolio_overview(params: Any, ctx: Any) -> Any:
  """The withApiV1('portfolio.overview') handler (scope companies:read): `ctx` is the v1 context (session, user_id,
  request_id, allowed_company_ids)."""
  parsed = parse_portfolio_query(params)
  if isinstance(parsed, ZodValidationError):
    return public_v1.v1_validation_error(ctx, parsed)
  if isinstance(parsed, list):
    return public_v1.v1_validation_error(ctx, {"issues": parsed})
  data = await portfolio_overview_data(ctx.session, ctx.user_id, parsed, ctx.allowed_company_ids)
  return public_v1.ok(data, request_id=ctx.request_id)
