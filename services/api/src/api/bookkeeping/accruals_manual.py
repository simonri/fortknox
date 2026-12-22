"""What a periodisering set up by hand may spread (port of src/lib/bookkeeping/accruals/manual.ts, in part).

bookkeeping.api.13 ports readAccrualRoom and what it stands on, for GET /bookkeeping/accruals/available;
createManualAccrualSchedule, cancelManualSchedule and cancelManualSchedulesForOrigin are bookkeeping.api.14's, which
adds them here.

The amount a deferral may spread is what remains on the balance account (accrual room): the account's balance over the
whole ledger, from its latest ingående balans on, less the months not yet posted of the other active deferrals on the
same account, and never more than the origin verifikat or the ingående balans put there. Months already dissolved, by an
earlier system's vouchers or by hand, are already off the balance, so a migrated plan can only take what is left. An
upplupen kostnad (expense on 29xx) or upplupen intäkt (revenue on 17xx) books before anything is on the account and has
no such limit.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.accruals_accounts import AccrualDirection, is_accrued_balance_account, is_interim_balance_account
from api.bookkeeping.accruals_compute import first_of_month, last_of_month
from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_entry_lines
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.common.account_ib_floor import account_ib_floor
from api.common.dates import today_iso_stockholm
from api.money import round_ore, sum_ore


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
  if isinstance(error, ManualAccrualError):
    return OperationOutcome(ok=False, code=error.code, details=error.details, message_sv=error.message_sv)
  return OperationOutcome(ok=False, code=fallback_code, error=error)
