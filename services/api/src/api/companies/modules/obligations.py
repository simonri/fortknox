"""Open obligations: what still has to be settled through a package before a package that was switched off may
disappear (port of src/lib/modules/obligations.ts, ported early by tenancy.api.06 for the capabilities loader).

Winding down: "off" closes the doors that start new work and keeps the obligations running, so a switched-off package
with anything below still open resolves to `winding_down` (api.companies.modules.capabilities): its pages, tools and
Att göra rows stay reachable and only its start doors refuse. Once nothing is open it resolves to `off` and disappears
from the menu and tools/list.

One small read-only probe per obligation, each answering "is there at least one?" with a LIMIT 1 read on an indexed
company_id column (two or three reads where one table cannot say it alone). Probes run only for packages that are
switched off, so a company with every package on never runs one.

Conservative on purpose: a failed read counts its obligation as open (a package stays visible a request longer),
because hiding open work on a guess is the worse error. Each probe reads inside a savepoint, so a failed one leaves the
caller's transaction usable. Accounted ran the probes in parallel; one AsyncSession runs them one after another.

Not the same list as package_open_obligations, which the "hide an unused package" detector reads: that one asks
whether a package is in use at all, this one asks what must be settled before the package may disappear.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Literal, TypeGuard, get_args
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.logger import create_logger
from api.companies.modules.packages import PackageId
from api.companies.profiles import SwitchablePackageId
from api.invoices.rot_rut_payout_matching import OPEN_ROT_RUT_PAYOUT_STATUSES
from api.money import round_ore
from api.salary.agi.reporting_period import agi_reporting_period, format_agi_period_dashed

log = create_logger("modules/obligations")

type ObligationCode = Literal[
  "active_bank_connection",
  "unpaid_customer_invoices",
  "active_recurring_invoices",
  "open_collection_cases",
  "open_rot_rut_payout_requests",
  "unpaid_supplier_invoices",
  "payments_in_flight",
  "unhandled_documents",
  "unpaid_expense_claims",
  "unbooked_mileage",
  "open_salary_runs",
  "unfiled_agi",
  "unmatched_salary_payments",
  "active_assets",
  "active_pos_connection",
  "unbooked_pos_days",
  "active_webshop_connection",
  "unbooked_webshop_orders",
]

OBLIGATION_CODES: tuple[ObligationCode, ...] = get_args(ObligationCode.__value__)

# The obligations each switchable package can have, in the order they are shown.
PACKAGE_OBLIGATIONS: Mapping[SwitchablePackageId, tuple[ObligationCode, ...]] = {
  "bank": ("active_bank_connection",),
  "customer-invoices": (
    "unpaid_customer_invoices",
    "active_recurring_invoices",
    "open_collection_cases",
    "open_rot_rut_payout_requests",
  ),
  "supplier-invoices-and-payments": ("unpaid_supplier_invoices", "payments_in_flight"),
  "receipts-and-documents": ("unhandled_documents",),
  "expenses": ("unpaid_expense_claims", "unbooked_mileage"),
  "payroll": ("open_salary_runs", "unfiled_agi", "unmatched_salary_payments"),
  "assets": ("active_assets",),
  "pos-and-webshop": (
    "active_pos_connection",
    "unbooked_pos_days",
    "active_webshop_connection",
    "unbooked_webshop_orders",
  ),
}

# What each obligation is, as a phrase that completes "det finns ..." (sv) and "there are ..." (en): the agent
# briefing, the v1 package list and the refusal text read these. The Anpassa page has its own copy in the messages files.
OBLIGATION_LABELS: Mapping[ObligationCode, Mapping[Literal["sv", "en"], str]] = {
  "active_bank_connection": {"sv": "en aktiv bankkoppling", "en": "an active bank connection"},
  "unpaid_customer_invoices": {"sv": "obetalda kundfakturor", "en": "unpaid customer invoices"},
  "active_recurring_invoices": {"sv": "aktiva återkommande fakturor", "en": "active recurring invoices"},
  "open_collection_cases": {"sv": "öppna inkassoärenden", "en": "open collection cases"},
  "open_rot_rut_payout_requests": {
    "sv": "ROT/RUT-begäranden där utbetalningen från Skatteverket inte är bokförd",
    "en": "ROT/RUT payout requests whose payout from Skatteverket is not yet booked",
  },
  "unpaid_supplier_invoices": {"sv": "obetalda leverantörsfakturor", "en": "unpaid supplier invoices"},
  "payments_in_flight": {"sv": "betalningar som är på väg", "en": "payments on their way"},
  "unhandled_documents": {"sv": "underlag som inte är hanterade", "en": "documents not yet handled"},
  "unpaid_expense_claims": {"sv": "utlägg som inte är utbetalda", "en": "expense claims not yet paid out"},
  "unbooked_mileage": {"sv": "resor i körjournalen som inte är bokförda", "en": "mileage trips not yet booked"},
  "open_salary_runs": {"sv": "lönekörningar som inte är betalda och bokförda", "en": "salary runs not yet paid and booked"},
  "unfiled_agi": {"sv": "arbetsgivardeklarationer som inte är inlämnade", "en": "employer declarations (AGI) not yet filed"},
  "unmatched_salary_payments": {"sv": "löneutbetalningar som inte är matchade mot banken", "en": "salary payouts not yet matched to the bank"},
  "active_assets": {"sv": "inventarier som fortfarande skrivs av", "en": "fixed assets still being depreciated"},
  "active_pos_connection": {"sv": "ett kopplat kassasystem", "en": "a connected point-of-sale system"},
  "unbooked_pos_days": {"sv": "kassadagar som inte är bokförda", "en": "point-of-sale days not yet booked"},
  "active_webshop_connection": {"sv": "en kopplad webbshop", "en": "a connected webshop"},
  "unbooked_webshop_orders": {"sv": "webbshopsordrar som inte är bokförda", "en": "webshop orders not yet booked"},
}


def is_obligation_code(code: str) -> TypeGuard[ObligationCode]:
  return code in OBLIGATION_CODES


def _join(parts: Sequence[str], conjunction: str) -> str:
  if len(parts) <= 1:
    return "".join(parts)
  return f"{', '.join(parts[:-1])} {conjunction} {parts[-1]}"


def obligations_phrase_sv(codes: Sequence[str]) -> str:
  """ "obetalda kundfakturor och öppna inkassoärenden": the obligations as one Swedish phrase."""
  return _join([OBLIGATION_LABELS[c]["sv"] for c in codes if is_obligation_code(c)], "och")


def obligations_phrase_en(codes: Sequence[str]) -> str:
  """The obligations as one English phrase."""
  return _join([OBLIGATION_LABELS[c]["en"] for c in codes if is_obligation_code(c)], "and")


@dataclass(frozen=True, slots=True)
class _ProbeContext:
  session: AsyncSession
  company_id: str
  # Today in Stockholm (YYYY-MM-DD).
  today: str


type _Probe = Callable[[_ProbeContext], Awaitable[bool]]

# How far back a salary payout is looked at for its AGI and its bank match.
RECENT_PAYOUT_DAYS = 92
# The most rows a probe that has to look at rows reads; at the cap it answers open.
PROBE_ROW_CAP = 200


def _failed_open(code: ObligationCode, company_id: str, message: str | None) -> bool:
  """The read failed: the obligation counts as open."""
  log.warn("obligation probe failed: counted as open", {"code": code, "companyId": company_id, "error": message})
  return True


async def _rows(ctx: _ProbeContext, sql: str, params: Mapping[str, Any] | None = None) -> list[Any]:
  async with ctx.session.begin_nested():
    return list((await ctx.session.execute(text(sql), {"c": ctx.company_id, **(params or {})})).all())


async def _exists(code: ObligationCode, ctx: _ProbeContext, table: str, where: str = "", params: Mapping[str, Any] | None = None) -> bool:
  """ "Is there at least one row?" for one table and its filters."""
  try:
    found = await _rows(ctx, f"SELECT id FROM {table} WHERE company_id = CAST(:c AS uuid){f' AND {where}' if where else ''} LIMIT 1", params)
  except Exception as e:
    return _failed_open(code, ctx.company_id, str(e))
  return len(found) > 0


async def _unfiled_agi(ctx: _ProbeContext) -> bool:
  """An AGI not filed for a recent payout: a paid or booked run whose payout month is the redovisningsperiod and that
  no filing signal covers: the kvittens stamp on the run, a submitted, accepted or exported declaration for it, or the
  period's AGI deadline completed (filed outside the app). Older periods are left to the deadline calendar."""
  since = add_days_iso(ctx.today, -RECENT_PAYOUT_DAYS)
  try:
    runs = await _rows(
      ctx,
      """
        SELECT id::text AS id, period_year, period_month, payment_date::text AS payment_date FROM salary_runs
        WHERE company_id = CAST(:c AS uuid) AND status IN ('paid', 'booked') AND agi_submitted_at IS NULL
          AND payment_date >= CAST(:since AS date)
        LIMIT :cap
      """,
      {"since": date.fromisoformat(since), "cap": PROBE_ROW_CAP},
    )
  except Exception as e:
    return _failed_open("unfiled_agi", ctx.company_id, str(e))
  recent = [dict(r._mapping) for r in runs]
  if not recent:
    return False

  def period_of(run: dict[str, Any]) -> str:
    return format_agi_period_dashed(agi_reporting_period(run))

  try:
    declarations = await _rows(
      ctx,
      """
        SELECT salary_run_id::text AS salary_run_id FROM agi_declarations
        WHERE company_id = CAST(:c AS uuid) AND salary_run_id = ANY(CAST(:runs AS uuid[]))
          AND status IN ('submitted', 'accepted', 'exported')
      """,
      {"runs": [r["id"] for r in recent]},
    )
  except Exception as e:
    return _failed_open("unfiled_agi", ctx.company_id, str(e))
  try:
    deadlines = await _rows(
      ctx,
      """
        SELECT tax_period FROM deadlines
        WHERE company_id = CAST(:c AS uuid) AND tax_deadline_type = 'arbetsgivardeklaration' AND is_completed = true
          AND tax_period = ANY(CAST(:periods AS text[]))
      """,
      {"periods": list(dict.fromkeys(period_of(r) for r in recent))},
    )
  except Exception as e:
    return _failed_open("unfiled_agi", ctx.company_id, str(e))
  filed_runs = {d.salary_run_id for d in declarations}
  filed_periods = {d.tax_period for d in deadlines}
  return any(run["id"] not in filed_runs and period_of(run) not in filed_periods for run in recent)


async def _unmatched_salary_payments(ctx: _ProbeContext) -> bool:
  """A salary payout not matched to the bank: a recently booked run whose salary voucher no bank line is linked to,
  while the company already has bank lines from that payout date on, so the payout's line has arrived and waits for
  its match."""
  since = add_days_iso(ctx.today, -RECENT_PAYOUT_DAYS)
  try:
    runs = await _rows(
      ctx,
      """
        SELECT id::text AS id, payment_date::text AS payment_date, salary_entry_id::text AS salary_entry_id FROM salary_runs
        WHERE company_id = CAST(:c AS uuid) AND status = 'booked' AND salary_entry_id IS NOT NULL
          AND payment_date >= CAST(:since AS date) AND payment_date <= CAST(:today AS date)
        LIMIT :cap
      """,
      {"since": date.fromisoformat(since), "today": date.fromisoformat(ctx.today), "cap": PROBE_ROW_CAP},
    )
  except Exception as e:
    return _failed_open("unmatched_salary_payments", ctx.company_id, str(e))
  booked = [r for r in runs if r.salary_entry_id]
  if not booked:
    return False
  try:
    linked = await _rows(
      ctx,
      """
        SELECT journal_entry_id::text AS journal_entry_id FROM transactions
        WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = ANY(CAST(:entries AS uuid[]))
      """,
      {"entries": [r.salary_entry_id for r in booked]},
    )
  except Exception as e:
    return _failed_open("unmatched_salary_payments", ctx.company_id, str(e))
  matched = {t.journal_entry_id for t in linked}
  unmatched = [r for r in booked if r.salary_entry_id not in matched]
  if not unmatched:
    return False
  earliest = sorted(r.payment_date for r in unmatched)[0]
  return await _exists("unmatched_salary_payments", ctx, "transactions", "date >= CAST(:earliest AS date)", {"earliest": date.fromisoformat(earliest)})


async def _active_assets(ctx: _ProbeContext) -> bool:
  """Fixed assets still being depreciated: an asset in the register, not disposed, whose depreciable amount (cost less
  residual value, less what was depreciated before it entered the app) exceeds the planenlig depreciation already
  posted. A fully depreciated asset stays in the register (BFNAR 2013:2 chapter 4) without work to do."""
  try:
    rows = await _rows(
      ctx,
      """
        SELECT id::text AS id, acquisition_cost, salvage_value, opening_accumulated_depreciation FROM assets
        WHERE company_id = CAST(:c AS uuid) AND disposed_at IS NULL
        LIMIT :cap
      """,
      {"cap": PROBE_ROW_CAP},
    )
  except Exception as e:
    return _failed_open("active_assets", ctx.company_id, str(e))
  if len(rows) >= PROBE_ROW_CAP:
    return True
  depreciable: dict[str, Decimal] = {}
  for row in rows:
    amount = round_ore(Decimal(row.acquisition_cost) - Decimal(row.salvage_value or 0) - Decimal(row.opening_accumulated_depreciation or 0))
    if amount > 0:
      depreciable[row.id] = amount
  if not depreciable:
    return False
  try:
    posted = await _rows(
      ctx,
      """
        SELECT asset_id::text AS asset_id, planned_depreciation FROM depreciation_schedules
        WHERE company_id = CAST(:c AS uuid) AND asset_id = ANY(CAST(:assets AS uuid[])) AND journal_entry_id IS NOT NULL
      """,
      {"assets": list(depreciable)},
    )
  except Exception as e:
    return _failed_open("active_assets", ctx.company_id, str(e))
  for row in posted:
    left = depreciable.get(row.asset_id)
    if left is not None:
      depreciable[row.asset_id] = round_ore(left - Decimal(row.planned_depreciation))
  return any(left > 0 for left in depreciable.values())


async def _unhandled_documents(ctx: _ProbeContext) -> bool:
  # Kvitton och underlag: the Att göra inbox row's own predicate.
  from api.agent.service import count_inbox_documents

  return await count_inbox_documents(ctx.session, ctx.company_id) > 0


async def _active_webshop_connection(ctx: _ProbeContext) -> bool:
  found = [
    await _exists("active_webshop_connection", ctx, table, "status <> 'revoked'")
    for table in ("woocommerce_connections", "shopify_connections", "zettle_connections")
  ]
  return any(found)


def _probe(code: ObligationCode, table: str, where: str = "", params: Mapping[str, Any] | None = None) -> _Probe:
  async def run(ctx: _ProbeContext) -> bool:
    return await _exists(code, ctx, table, where, params)

  return run


_PROBES: Mapping[ObligationCode, _Probe] = {
  # Bank: a live connection keeps reading bank lines in; disconnecting it lives in the package.
  "active_bank_connection": _probe("active_bank_connection", "bank_connections", "status IN ('active', 'pending_selection', 'error')"),
  # Kundfakturor: a receivable still open, invoices still generated, cases still open, Skatteverket's share of a
  # ROT/RUT invoice still to arrive. The receivable is the shared owed rule (lib/invoices/overdue.ts
  # filterOwedInvoices: an owed status, a real faktura, not a credit note, an open remainder): a sent credit note with
  # nothing remaining is not one and must not keep the package open.
  "unpaid_customer_invoices": _probe(
    "unpaid_customer_invoices",
    "invoices",
    "status IN ('sent', 'overdue', 'partially_paid') AND document_type = 'invoice' AND credited_invoice_id IS NULL AND total >= 0 AND remaining_amount > 0",
  ),
  "active_recurring_invoices": _probe("active_recurring_invoices", "recurring_invoice_schedules", "status = 'active'"),
  "open_collection_cases": _probe("open_collection_cases", "collection_cases", "is_open = true"),
  # A begäran om utbetalning whose payout is not booked yet: the pool the bank ingest's ROT/RUT matchers read, so
  # Skatteverket's payout still finds its begäran while the package winds down. Settled (a settlement voucher),
  # rejected and cancelled do not count.
  "open_rot_rut_payout_requests": _probe(
    "open_rot_rut_payout_requests",
    "rot_rut_payout_requests",
    "status = ANY(CAST(:statuses AS text[])) AND settlement_journal_entry_id IS NULL",
    {"statuses": list(OPEN_ROT_RUT_PAYOUT_STATUSES)},
  ),
  # Leverantörsfakturor och betalningar: a debt still to pay, a payment on its way.
  "unpaid_supplier_invoices": _probe(
    "unpaid_supplier_invoices",
    "supplier_invoices",
    "is_credit_note = false AND status IN ('registered', 'approved', 'partially_paid', 'overdue', 'disputed')",
  ),
  "payments_in_flight": _probe(
    "payments_in_flight",
    "payment_orders",
    "status IN ('draft', 'approved', 'submitted', 'awaiting_signature', 'awaiting_second_signer', 'accepted')",
  ),
  "unhandled_documents": _unhandled_documents,
  # Utlägg: people still to pay back, trips still to book.
  "unpaid_expense_claims": _probe("unpaid_expense_claims", "expense_claims", "status = 'registered'"),
  "unbooked_mileage": _probe("unbooked_mileage", "mileage_trips", "status = 'draft'"),
  # Lön: a run not yet paid and booked, its AGI, its bank match.
  "open_salary_runs": _probe("open_salary_runs", "salary_runs", "status IN ('draft', 'review', 'approved', 'paid')"),
  "unfiled_agi": _unfiled_agi,
  "unmatched_salary_payments": _unmatched_salary_payments,
  # Inventarier: depreciation still to post.
  "active_assets": _active_assets,
  # Kassa och webbshop: connections still reading sales in, days and orders not booked.
  "active_pos_connection": _probe("active_pos_connection", "pos_connections", "status <> 'disconnected'"),
  "unbooked_pos_days": _probe("unbooked_pos_days", "pos_sales_days", "status IN ('ready', 'needs_review')"),
  "active_webshop_connection": _active_webshop_connection,
  "unbooked_webshop_orders": _probe(
    "unbooked_webshop_orders",
    "webshop_orders",
    "journal_entry_id IS NULL AND invoice_id IS NULL AND manually_booked_at IS NULL AND (is_paid = true OR row_type = 'refund')",
  ),
}


async def probe_package_obligations(
  session: AsyncSession, company_id: UUID | str, package_id: SwitchablePackageId, *, today: str | None = None
) -> list[ObligationCode]:
  """Which of one package's obligations are open, in PACKAGE_OBLIGATIONS order."""
  ctx = _ProbeContext(session, str(company_id), today or today_iso_stockholm())
  codes = PACKAGE_OBLIGATIONS[package_id]
  open_codes: list[ObligationCode] = []
  for code in codes:
    try:
      is_open = await _PROBES[code](ctx)
    except Exception as e:
      is_open = _failed_open(code, ctx.company_id, str(e))
    if is_open:
      open_codes.append(code)
  return open_codes


async def load_open_obligations(
  session: AsyncSession, company_id: UUID | str, package_ids: Sequence[PackageId], *, today: str | None = None
) -> dict[PackageId, list[ObligationCode]]:
  """The open obligations of the given packages: every requested package gets an entry, an empty list when nothing is
  open. A package that is not switchable (Bokföring) is skipped: it never winds down."""
  result: dict[PackageId, list[ObligationCode]] = {}
  for package_id in package_ids:
    if package_id in PACKAGE_OBLIGATIONS:
      result[package_id] = await probe_package_obligations(session, company_id, package_id, today=today)  # type: ignore[arg-type]
  return result
