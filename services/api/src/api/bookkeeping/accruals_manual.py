"""Periodisering set up by hand (port of src/lib/bookkeeping/accruals/manual.ts, accounted#164): spread an amount already
on an interim account (17xx/29xx) over months, when no invoice line carries it: a migrated plan whose remaining months
still have to dissolve, an annual cost paid from the bank, a 17xx balance in the year's ingående balans. The plan then
runs on the same schedule, installments and catch-up as an invoice plan (create_accrual_schedule).

The amount a deferral may spread is what remains on the balance account (accrual room): the account's balance over the
whole ledger, from its latest ingående balans on, less the months not yet posted of the other active deferrals on the
same account, and never more than the origin verifikat or the ingående balans put there. Months already dissolved, by an
earlier system's vouchers or by hand, are already off the balance, so a migrated plan can only take what is left. An
upplupen kostnad (expense on 29xx) or upplupen intäkt (revenue on 17xx) books before anything is on the account and has
no such limit.

Undoing a manual plan (cancel_manual_schedule) cancels its pending months and stornoes the months it posted, the steps an
invoice credit runs; reversing its origin verifikat does the same (cancel_manual_schedules_for_origin, run on
journal_entry.reversed).
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.accruals_accounts import AccrualDirection, is_accrued_balance_account, is_interim_balance_account
from api.bookkeeping.accruals_compute import InstallmentPlan, compute_installments, count_calendar_months, first_of_month, last_of_month
from api.bookkeeping.accruals_service import AccrualScheduleSpec, CancelSchedulesResult, cancel_schedules, create_accrual_schedule
from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_entry_lines
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.result_account_ranges import is_bas_result_account
from api.bookkeeping.rows import pg_error_message, pg_row
from api.common.account_ib_floor import account_ib_floor
from api.common.dates import today_iso_stockholm
from api.common.format import format_amount
from api.money import Number, js_math_round, round_ore, sum_ore, to_double


class AccrualRoom(TypedDict):
  """What a deferral on one balance account may still spread, in SEK. `deferral` is False for an upplupen kostnad or
  intäkt: it has no limit and the amounts are None. `ledger_balance_sek` is the account's balance in the plan's
  direction (debit for a cost on 17xx, credit for revenue on 29xx), `planned_sek` the months not yet posted of the other
  active deferrals on it, `origin_amount_sek` what the origin verifikat or the ingående balans put there, and
  `available_sek` min(ledger_balance_sek - planned_sek, origin_amount_sek), never below 0."""

  balance_account: str
  direction: AccrualDirection
  deferral: bool
  ledger_balance_sek: Decimal | None
  planned_sek: Decimal | None
  origin_amount_sek: Decimal | None
  available_sek: Decimal | None


class ManualAccrualError(Exception):
  """A refusal with its structured-error code (api.common.error_registry)."""

  def __init__(self, code: str, details: dict[str, Any] | None = None, message_sv: str | None = None) -> None:
    super().__init__(code)
    self.code = code
    self.details = details
    self.message_sv = message_sv


@dataclass(frozen=True, slots=True)
class ResolvedOrigin:
  """`origin_journal_entry_id` is None for a plan from an ingående balans, named or not; `posting_floor_date` floors a
  deferral's dissolution dates; `origin_sek` is what the origin or the IB put on the account in the plan's direction,
  None for an upplupen post."""

  origin_journal_entry_id: str | None
  posting_floor_date: str
  origin_sek: Decimal | None


def _in_direction(debit_minus_credit: Decimal, direction: AccrualDirection) -> Decimal:
  """Debit minus credit, turned to the plan's direction: a cost reads a debit balance, revenue a credit one."""
  return round_ore(debit_minus_credit) if direction == "expense" else round_ore(-debit_minus_credit)


def _amount(value: Any) -> Decimal:
  return Decimal(str(value)) if value is not None else Decimal(0)


def _to_ore(amount: Number) -> float:
  """`Math.round(amount * 100)`."""
  return js_math_round(to_double(amount) * 100)


def _net_on(lines: Iterable[Mapping[str, Any]], account: str) -> Decimal:
  return sum_ore([_amount(line["debit_amount"]) - _amount(line["credit_amount"]) for line in lines if line["account_number"] == account])


async def _ledger_balance(session: AsyncSession, company_id: UUID, account: str) -> Decimal:
  """Debit minus credit on one account over the whole ledger, from its latest ingående balans on, posted and reversed
  verifikat alike (a storno and its original both count, as in every ledger balance)."""
  floor = await account_ib_floor(session, company_id, account, None)

  def entries(query: EntryLinesQuery) -> EntryLinesQuery:
    scoped = query.eq("company_id", company_id).in_("status", ["posted", "reversed"])
    return scoped.gte("entry_date", floor.floor_date.isoformat()) if floor else scoped

  rows = await fetch_entry_lines(
    session,
    line_columns="account_number, debit_amount, credit_amount",
    filter_entries=entries,
    filter_lines=lambda query: query.eq("account_number", account),
    attach_entries_as=None,
  )
  return _net_on(rows, account)


async def _planned_on(session: AsyncSession, company_id: UUID, direction: AccrualDirection, account: str) -> Decimal:
  """The months not yet posted of the active schedules on `account` in `direction`."""
  rows = await session.execute(
    text("""
      SELECT i.amount
        FROM accrual_schedules s
        JOIN accrual_schedule_installments i ON i.schedule_id = s.id AND i.status = 'pending'
       WHERE s.company_id = :c AND s.status = 'active' AND s.direction = :d AND s.balance_account = :a
    """),
    {"c": company_id, "d": direction, "a": account},
  )
  return sum_ore(list(rows.scalars()))


async def _load_origin(session: AsyncSession, company_id: UUID, entry_id: str) -> tuple[Mapping[str, Any], list[Mapping[str, Any]]]:
  entry = (
    (
      await session.execute(
        text("""
          SELECT id::text AS id, entry_date::text AS entry_date, status, source_type, reversed_by_id
            FROM journal_entries WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
        """),
        {"id": entry_id, "c": company_id},
      )
    )
    .mappings()
    .one_or_none()
  )
  if entry is None:
    raise ManualAccrualError("ACCRUAL_ORIGIN_NOT_FOUND")
  # reverse_entry marks the original 'reversed' and links its storno; either alone means the verifikat no longer stands.
  if entry["status"] == "reversed" or entry["reversed_by_id"]:
    raise ManualAccrualError("ACCRUAL_ORIGIN_REVERSED")
  if entry["status"] != "posted":
    raise ManualAccrualError("ACCRUAL_ORIGIN_NOT_FOUND")
  lines = await session.execute(
    text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(CAST(:id AS text) AS uuid)"),
    {"id": entry_id},
  )
  return entry, list(lines.mappings().all())


async def resolve_origin(session: AsyncSession, company_id: UUID, input_: Mapping[str, Any], *, deferral: bool) -> ResolvedOrigin:
  """Where the plan's amount came from (`input_`: direction, balance_account, period_start and optionally
  origin_journal_entry_id). A named verifikat must stand and carry the balance account (for a deferral: an amount in the
  plan's direction); one that is itself an ingående balans counts as the IB, with no origin link, so replacing the IB
  when year-end is re-run leaves the plan alone. Without one, a deferral takes the latest IB on the account through the
  plan's first month, every same-date IB verifikat added up; an upplupen post needs none and floors at its first month."""
  account, direction = input_["balance_account"], input_["direction"]
  if input_.get("origin_journal_entry_id"):
    entry, lines = await _load_origin(session, company_id, input_["origin_journal_entry_id"])
    amount = _in_direction(_net_on(lines, account), direction)
    if not any(line["account_number"] == account for line in lines) or (deferral and amount <= 0):
      raise ManualAccrualError("ACCRUAL_ORIGIN_ACCOUNT_MISSING", {"balance_account": account})
    return ResolvedOrigin(
      origin_journal_entry_id=None if entry["source_type"] == "opening_balance" else entry["id"],
      posting_floor_date=entry["entry_date"],
      origin_sek=amount if deferral else None,
    )
  if not deferral:
    return ResolvedOrigin(origin_journal_entry_id=None, posting_floor_date=first_of_month(input_["period_start"]), origin_sek=None)
  floor = await account_ib_floor(session, company_id, account, date.fromisoformat(last_of_month(input_["period_start"])))
  amount = _in_direction(floor.amount, direction) if floor else Decimal(0)
  if floor is None or amount <= 0:
    raise ManualAccrualError("ACCRUAL_OPENING_BALANCE_MISSING", {"balance_account": account})
  return ResolvedOrigin(origin_journal_entry_id=None, posting_floor_date=floor.floor_date.isoformat(), origin_sek=amount)


async def room_on(session: AsyncSession, company_id: UUID, direction: AccrualDirection, account: str, origin_sek: Decimal) -> AccrualRoom:
  """The room on a deferral's account, given what its origin put there."""
  ledger_sek = _in_direction(await _ledger_balance(session, company_id, account), direction)
  planned = await _planned_on(session, company_id, direction, account)
  return {
    "balance_account": account,
    "direction": direction,
    "deferral": True,
    "ledger_balance_sek": ledger_sek,
    "planned_sek": planned,
    "origin_amount_sek": origin_sek,
    "available_sek": round_ore(max(Decimal(0), min(round_ore(ledger_sek - planned), origin_sek))),
  }


def assert_balance_account(account: str) -> None:
  if not is_interim_balance_account(account):
    raise ManualAccrualError("ACCRUAL_BALANCE_ACCOUNT_INVALID")


async def read_accrual_room(session: AsyncSession, company_id: UUID, input_: Mapping[str, Any]) -> OperationOutcome:
  """readAccrualRoom: what a new plan on `balance_account` may spread (AccrualRoom), for the dialog's prefill and its
  "kvar att periodisera" line. `period_start` (default today) picks the ingående balans when no origin is named."""
  account, direction = input_["balance_account"], input_["direction"]
  try:
    assert_balance_account(account)
    if is_accrued_balance_account(direction, account):
      unlimited: AccrualRoom = {
        "balance_account": account,
        "direction": direction,
        "deferral": False,
        "ledger_balance_sek": None,
        "planned_sek": None,
        "origin_amount_sek": None,
        "available_sek": None,
      }
      return OperationOutcome(ok=True, data=unlimited)
    async with session.begin_nested():
      origin = await resolve_origin(session, company_id, {**input_, "period_start": input_.get("period_start") or today_iso_stockholm()}, deferral=True)
      return OperationOutcome(ok=True, data=await room_on(session, company_id, direction, account, origin.origin_sek or Decimal(0)))
  except Exception as error:
    return manual_accrual_failure(error, "ACCRUAL_ROOM_FAILED")


def manual_accrual_failure(error: Exception, fallback_code: str = "ACCRUAL_CREATE_FAILED") -> OperationOutcome:
  """A refusal as an operation outcome; anything unexpected answers `fallback_code` with the error."""
  if isinstance(error, ManualAccrualError):
    return OperationOutcome(ok=False, code=error.code, details=error.details, message_sv=error.message_sv)
  return OperationOutcome(ok=False, code=fallback_code, error=error)


@dataclass(frozen=True, slots=True)
class _ManualPlan:
  spec: AccrualScheduleSpec
  origin: ResolvedOrigin
  room: AccrualRoom | None
  installments: list[InstallmentPlan]


def _period_end(input_: Mapping[str, Any]) -> str:
  period_start: str = input_["period_start"]
  if input_.get("period_end"):
    if first_of_month(input_["period_end"]) < first_of_month(period_start):
      raise ManualAccrualError("ACCRUAL_PERIOD_REQUIRED")
    return input_["period_end"]
  months = input_.get("months")
  if not months or months != int(months) or months < 1:
    raise ManualAccrualError("ACCRUAL_PERIOD_REQUIRED")
  last_month = int(period_start[0:4]) * 12 + int(period_start[5:7]) - 1 + int(months) - 1
  return last_of_month(f"{last_month // 12:04d}-{last_month % 12 + 1:02d}-01")


async def _plan_manual(session: AsyncSession, company_id: UUID, input_: Mapping[str, Any]) -> _ManualPlan:
  """What the input books: its spec, its origin, the room on its account and its months, or the refusal."""
  amount, account, direction = input_["amount_sek"], input_["balance_account"], input_["direction"]
  if not amount > 0:
    raise ManualAccrualError("ACCRUAL_AMOUNT_INVALID")
  assert_balance_account(account)
  if not is_bas_result_account(input_["target_account"]):
    raise ManualAccrualError("ACCRUAL_TARGET_ACCOUNT_INVALID")
  end = last_of_month(_period_end(input_))
  period_start = first_of_month(input_["period_start"])
  # Every month needs at least one öre (the installment CHECK).
  if _to_ore(amount) < count_calendar_months(period_start, end):
    raise ManualAccrualError("ACCRUAL_AMOUNT_INVALID")
  installments = compute_installments(amount, period_start, end)
  deferral = not is_accrued_balance_account(direction, account)
  origin = await resolve_origin(session, company_id, input_, deferral=deferral)

  room: AccrualRoom | None = None
  if deferral:
    room = await room_on(session, company_id, direction, account, origin.origin_sek or Decimal(0))
    available = room["available_sek"] or Decimal(0)
    if _to_ore(amount) > _to_ore(available):
      raise ManualAccrualError(
        "ACCRUAL_BALANCE_EXCEEDED",
        {
          "balance_account": account,
          "available_sek": available,
          "ledger_balance_sek": room["ledger_balance_sek"],
          "planned_sek": room["planned_sek"],
          "origin_amount_sek": room["origin_amount_sek"],
        },
        f"Det finns {format_amount(available)} kr kvar att periodisera på {account}. "
        + "Ange det belopp som återstår och den första månad som inte redan är upplöst: en månad som redan "
        + "bokförts, här eller i ett tidigare system, får inte bokföras igen.",
      )

  return _ManualPlan(
    spec=AccrualScheduleSpec(
      direction=direction,
      source_kind="manual",
      balance_account=account,
      target_account=input_["target_account"],
      total_amount_sek=round_ore(amount),
      period_start=period_start,
      period_end=end,
      description=input_["description"],
      dimensions=input_.get("dimensions"),
    ),
    origin=origin,
    room=room,
    installments=installments,
  )


def _plan_preview(plan: _ManualPlan) -> dict[str, Any]:
  """The dry run's answer, with the TS spec's own keys (a staged operation stores and shows it)."""
  spec, room = plan.spec, plan.room
  return {
    "direction": spec.direction,
    "sourceKind": spec.source_kind,
    "balanceAccount": spec.balance_account,
    "targetAccount": spec.target_account,
    "totalAmountSek": spec.total_amount_sek,
    "periodStart": spec.period_start,
    "periodEnd": spec.period_end,
    "description": spec.description,
    **({} if spec.dimensions is None else {"dimensions": spec.dimensions}),
    "origin_journal_entry_id": plan.origin.origin_journal_entry_id,
    "posting_floor_date": plan.origin.posting_floor_date,
    "available_sek": room["available_sek"] if room else None,
    "ledger_balance_sek": room["ledger_balance_sek"] if room else None,
    "planned_sek": room["planned_sek"] if room else None,
    "installments": [{"period_month": i.period_month, "amount": i.amount} for i in plan.installments],
  }


async def create_manual_accrual_schedule(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """createManualAccrualSchedule: create a manual periodisering, or answer its months on a dry run (`input_`:
  ManualAccrualInput's keys). The one service behind the dashboard route, the v1 endpoint and the staged MCP tool
  (operation accrual-schedules.create)."""
  try:
    async with ctx.session.begin_nested():
      plan = await _plan_manual(ctx.session, ctx.company_id, input_)
    if dry_run:
      return OperationOutcome(ok=True, dry_run=True, preview=_plan_preview(plan))
    schedule = await create_accrual_schedule(
      ctx.session,
      ctx.company_id,
      ctx.user_id,
      plan.spec,
      origin_journal_entry_id=plan.origin.origin_journal_entry_id,
      posting_floor_date=plan.origin.posting_floor_date,
    )
    return OperationOutcome(ok=True, data=schedule, created=True)
  except Exception as error:
    return manual_accrual_failure(error)


async def _schedule_with_installments(session: AsyncSession, company_id: UUID, schedule_id: str) -> tuple[dict[str, Any], list[Mapping[str, Any]]] | None:
  params = {"c": company_id, "s": schedule_id}
  async with session.begin_nested():
    row = (
      (await session.execute(text("SELECT * FROM accrual_schedules WHERE company_id = :c AND id = CAST(CAST(:s AS text) AS uuid)"), params))
      .mappings()
      .one_or_none()
    )
    if row is None:
      return None
    installments = await session.execute(
      text("""
        SELECT to_char(period_month, 'YYYY-MM-DD') AS period_month, amount, status, journal_entry_id::text AS journal_entry_id
          FROM accrual_schedule_installments
         WHERE company_id = :c AND schedule_id = CAST(CAST(:s AS text) AS uuid)
         ORDER BY period_month
      """),
      params,
    )
    return pg_row(row), list(installments.mappings().all())


async def cancel_manual_schedule(ctx: OperationContext, schedule_id: str, *, dry_run: bool, today: str | None = None) -> OperationOutcome:
  """cancelManualSchedule, "Ångra periodisering": undo a manual plan. Its pending months are cancelled and every month it
  posted is stornoed (dated today when today lies in the month's own fiscal year, else on the month's own date), so the
  whole amount is back on the balance account. An invoice plan is refused: crediting the invoice cancels it and keeps the
  invoice in step. A plan whose earlier undo left a storno undone is still active and can be undone again. A dry run
  answers the months it would cancel and reverse and writes nothing."""
  try:
    loaded = await _schedule_with_installments(ctx.session, ctx.company_id, schedule_id)
    if loaded is None:
      return OperationOutcome(ok=False, code="ACCRUAL_NOT_FOUND")
    schedule, installments = loaded
    if schedule["source_kind"] != "manual":
      return OperationOutcome(ok=False, code="ACCRUAL_CANCEL_NOT_MANUAL")
    if schedule["status"] == "cancelled":
      return OperationOutcome(ok=False, code="ACCRUAL_NOT_ACTIVE", details={"currentStatus": schedule["status"]})

    pending = [i for i in installments if i["status"] == "pending"]
    posted = [i for i in installments if i["status"] == "posted"]
    if dry_run:
      return OperationOutcome(
        ok=True,
        dry_run=True,
        preview={
          "accrual_schedule_id": schedule["id"],
          "balance_account": schedule["balance_account"],
          "cancel_months": [i["period_month"] for i in pending],
          "reverse_months": [{"period_month": i["period_month"], "amount": i["amount"], "journal_entry_id": i["journal_entry_id"]} for i in posted],
          "reversed_amount": sum_ore([i["amount"] for i in posted]),
        },
      )

    result = await cancel_schedules(
      ctx.session,
      ctx.company_id,
      ctx.user_id,
      [schedule],
      reversal_date=today if today is not None else today_iso_stockholm(),
      failure_prefix="Storno vid ångrad periodisering misslyckades",
    )
    failed = result.failed_reversals
    warnings = (
      [
        {
          "code": "ACCRUAL_CANCEL_INCOMPLETE",
          "message_sv": f"{failed} bokförda månader kunde inte vändas, så periodiseringen är fortfarande aktiv. Se felet på månaderna och försök igen.",
          "message_en": f"{failed} posted months could not be reversed, so the schedule is still active. See the error on the months and try again.",
        }
      ]
      if failed > 0
      else []
    )
    return OperationOutcome(
      ok=True,
      data={
        "accrual_schedule_id": schedule["id"],
        # Still 'active' when a month's storno failed: its last_error says why.
        "status": "active" if failed > 0 else "cancelled",
        "cancelled_months": len(pending),
        "reversed_entries": result.reversed_entries,
        "failed_reversals": failed,
      },
      warnings=warnings,
    )
  except Exception as error:
    return manual_accrual_failure(error, "ACCRUAL_CANCEL_FAILED")


async def cancel_manual_schedules_for_origin(
  session: AsyncSession, company_id: UUID, user_id: UUID | str, origin_entry_id: str, *, reversal_date: str | None = None
) -> CancelSchedulesResult:
  """cancelManualSchedulesForOrigin: cancel the manual plans whose origin verifikat was just reversed, the way an invoice
  credit cancels the invoice's plans: the storno took the amount off the balance account, so the months the plans posted
  are stornoed too (dated `reversal_date`, the storno's date, inside each month's own year)."""
  try:
    async with session.begin_nested():
      rows = await session.execute(
        text("""
          SELECT * FROM accrual_schedules
           WHERE company_id = :c AND source_kind = 'manual' AND origin_journal_entry_id = CAST(CAST(:e AS text) AS uuid) AND status <> 'cancelled'
        """),
        {"c": company_id, "e": origin_entry_id},
      )
      schedules = [pg_row(row) for row in rows.mappings()]
  except DBAPIError as e:
    raise RuntimeError(f"Failed to load accrual schedules: {pg_error_message(e)}") from e
  if not schedules:
    return CancelSchedulesResult(cancelled_schedules=0, reversed_entries=0, failed_reversals=0)
  return await cancel_schedules(
    session, company_id, user_id, schedules, reversal_date=reversal_date, failure_prefix="Storno när ursprungsverifikatet vändes misslyckades"
  )
