"""Moms that Skatteverket has already charged or paid out but that still sits on the redovisningskonto för moms (2650) or the
momsfordran (1650) (port of src/lib/reports/vat-settlement-account-drift.ts).

A momsredovisning moves a period's net onto 2650 or 1650, and Skatteverket debits or pays it on the period's deadline, at the latest
about 130 days after the period ends. So on any date the accounts may hold only what was moved onto them in the last 150 days; what
exceeds that is older moms whose charge or payout was never booked against the account.

The balance is taken oldest first: every credit to 2650 (debit to 1650) inside the window is recent, whatever booked it, so one
payment covering two periods, a storno pair or a migrated opening balance never reads as drift. It is the huvudbok's balance: the
latest ingående balans plus what is booked after it (crm#1924). An ingående balans restates what stood on the account, so when the
window reaches back past it the verifikat before it say how much is recent, and only one with nothing before it counts as moved on at
its own date. What was already stale on the day of the last imported verifikat is the previous system's (`inherited`).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import fetch_entries_with_account_lines
from api.bookkeeping.ledger_balance import LEDGER_BALANCE_STATUSES, find_opening_balance_floor
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import add_days_iso
from api.common.js_collation import root_collation_key
from api.money import round_ore, sum_ore, to_double
from api.reports.repository import VatCloseCheckRepository
from api.reports.vat_settlement import VAT_REFUND_ACCOUNT, VAT_SETTLEMENT_ACCOUNT

SETTLEMENT_WINDOW_DAYS = 150
"""Days a period's net may lie on 2650/1650 before Skatteverket has charged or paid it."""

_LEDGER_START = date(1900, 1, 1)
"""Before any verifikat: the read runs over all history, the floors decide what counts."""
_ZERO = Decimal(0)


class SettlementEntryRow(TypedDict):
  """What one verifikat books on 2650 or 1650, its lines on the account summed. `cancelled`: stornerad, or the storno of another, so
  the pair cancels and is never named as a source."""

  account_number: str
  entry_date: str
  debit: Decimal
  credit: Decimal
  journal_entry_id: str
  voucher_label: str
  opening_balance: bool
  cancelled: bool


@dataclass(frozen=True, slots=True)
class SettlementFloor:
  """The latest ingående balans on an account on or before a date."""

  date: str
  entry_ids: Sequence[str]


type AccountFloors = Mapping[str, SettlementFloor | None]


@dataclass(frozen=True, slots=True)
class SettlementFloors:
  as_of: AccountFloors = field(default_factory=dict)
  cutover: AccountFloors = field(default_factory=dict)


class SettlementDriftEntry(TypedDict):
  """One verifikat the drift comes from: what it moved onto the account, and the part `counted` in the drift."""

  journal_entry_id: str
  voucher_label: str
  entry_date: str
  amount: Decimal
  counted: Decimal
  opening_balance: bool


class SettlementAccountAging(TypedDict):
  """One account on as_of: the huvudbok balance (moms att betala on 2650, att få tillbaka on 1650), how old it is and where the old
  part comes from. `drift` is `older` less `inherited`; `unattributed` the part of it no verifikat on the account explains."""

  account_number: str
  balance: Decimal
  counted_from: str | None
  window_start: str
  recent: Decimal
  older: Decimal
  inherited: Decimal
  drift: Decimal
  entries: list[SettlementDriftEntry]
  unattributed: Decimal


class SettlementAccountDrift(TypedDict):
  as_of: str
  payable: SettlementAccountAging
  receivable: SettlementAccountAging


@dataclass(frozen=True, slots=True)
class _Age:
  balance: Decimal
  recent: Decimal
  older: Decimal


def voucher_label_key(label: str) -> tuple[Any, int]:
  """The order of `a.localeCompare(b, 'sv', { numeric: true })` over voucher labels ("A-9" before "A-14")."""
  series, _, number = label.rpartition("-")
  return root_collation_key(series), int(number) if number else -1


def _moved(row: SettlementEntryRow) -> Decimal:
  """What the verifikat moves onto its account (credit on 2650, debit on 1650), net; negative when it takes off."""
  net = row["credit"] - row["debit"]
  return net if row["account_number"] == VAT_SETTLEMENT_ACCOUNT else -net


def _window_start_on(day: str) -> str:
  return add_days_iso(day, -(SETTLEMENT_WINDOW_DAYS - 1))


def _age_on(rows: Sequence[SettlementEntryRow], day: str, floor: SettlementFloor | None) -> _Age:
  """One account on `day`: its balance from the floor, and the part not moved onto it in the window before."""
  window_start = _window_start_on(day)
  # The verifikat before an ingående balans say how old it is; with none, it counts from its own date.
  floor_restates_rows = floor is not None and any(row["entry_date"] < floor.date for row in rows)
  balance = recent = _ZERO
  for row in rows:
    if row["entry_date"] > day:
      continue
    moved = _moved(row)
    if floor is None or row["entry_date"] >= floor.date:
      balance += moved
    restated = floor is not None and floor_restates_rows and row["journal_entry_id"] in floor.entry_ids
    if row["entry_date"] >= window_start and not restated:
      recent += max(moved, _ZERO)
  balance, recent = round_ore(balance), round_ore(recent)
  return _Age(balance, recent, max(_ZERO, round_ore(balance - recent)))


def _sources_of(rows: Sequence[SettlementEntryRow], day: str, amount: Decimal, floor: SettlementFloor | None) -> tuple[list[SettlementDriftEntry], Decimal]:
  """The verifikat `amount` of older moms comes from, and what they leave unexplained: the latest ones that moved moms onto the
  account before the window, newest first, until the amount is reached. An ingående balans ends the walk, since nothing before it is
  told apart from it, and a floor before the window bounds it."""
  window_start = _window_start_on(day)
  since = floor.date if floor and floor.date < window_start else ""
  older = [row for row in rows if since <= row["entry_date"] < window_start and not row["cancelled"] and _moved(row) > 0]
  older.sort(key=lambda row: voucher_label_key(row["voucher_label"]), reverse=True)
  older.sort(key=lambda row: row["opening_balance"])
  older.sort(key=lambda row: row["entry_date"], reverse=True)
  entries: list[SettlementDriftEntry] = []
  remaining = amount
  for row in older:
    if remaining <= 0:
      break
    moved = round_ore(_moved(row))
    counted = min(moved, remaining)
    entries.append(
      {
        "journal_entry_id": row["journal_entry_id"],
        "voucher_label": row["voucher_label"],
        "entry_date": row["entry_date"],
        "amount": moved,
        "counted": counted,
        "opening_balance": row["opening_balance"],
      }
    )
    remaining = round_ore(remaining - counted)
    if row["opening_balance"]:
      break
  return entries, max(_ZERO, remaining)


def _aging_of(rows: Sequence[SettlementEntryRow], account: str, as_of: str, cutover: str | None, floors: SettlementFloors) -> SettlementAccountAging:
  own = [row for row in rows if row["account_number"] == account]
  floor = floors.as_of.get(account)
  now = _age_on(own, as_of, floor)
  inherited = _age_on(own, cutover, floors.cutover.get(account)).older if cutover and cutover < as_of else _ZERO
  drift = max(_ZERO, round_ore(now.older - inherited))
  entries, unattributed = _sources_of(own, as_of, drift, floor)
  return {
    "account_number": account,
    "balance": now.balance,
    "counted_from": floor.date if floor else None,
    "window_start": _window_start_on(as_of),
    "recent": now.recent,
    "older": now.older,
    "inherited": inherited,
    "drift": drift,
    "entries": entries,
    "unattributed": unattributed,
  }


def settlement_account_drift(
  rows: Sequence[SettlementEntryRow], as_of: str, cutover: str | None, floors: SettlementFloors | None = None
) -> SettlementAccountDrift:
  """settlementAccountDrift: the drift on `as_of`, less what was already stale at `cutover` (the last imported verifikat). `rows` is
  every verifikat on the two accounts through `as_of`; without floors the balance runs over all history."""
  known = floors or SettlementFloors()
  return {
    "as_of": as_of,
    "payable": _aging_of(rows, VAT_SETTLEMENT_ACCOUNT, as_of, cutover, known),
    "receivable": _aging_of(rows, VAT_REFUND_ACCOUNT, as_of, cutover, known),
  }


async def compute_settlement_account_drift(session: AsyncSession, company_id: UUID | str, as_of: str) -> SettlementAccountDrift:
  """computeSettlementAccountDrift: settlement_account_drift over the company's own ledger. A read that fails raises."""
  accounts = (VAT_SETTLEMENT_ACCOUNT, VAT_REFUND_ACCOUNT)
  entries = await fetch_entries_with_account_lines(
    session,
    UUID(str(company_id)),
    start=_LEDGER_START,
    end=date.fromisoformat(as_of),
    accounts=accounts,
    statuses=LEDGER_BALANCE_STATUSES,
    all_lines=False,
  )
  cutover = await VatCloseCheckRepository(session, company_id).last_import_date()

  async def floor_on(account: str, day: str) -> SettlementFloor | None:
    floor = await find_opening_balance_floor(session, company_id, account, day)
    return SettlementFloor(floor.date, floor.entry_ids) if floor else None

  floors_as_of = {account: await floor_on(account, as_of) for account in accounts}
  # The floor on the cutover is the one on as_of unless an ingående balans lies between the two days.
  floors_cutover = {
    account: await floor_on(account, cutover) if cutover and cutover < as_of and floor and floor.date > cutover else floor
    for account, floor in floors_as_of.items()
  }

  rows: list[SettlementEntryRow] = []
  for entry in entries:
    for account in accounts:
      if lines := [line for line in entry["lines"] if line["account_number"] == account]:
        rows.append(
          {
            "account_number": account,
            "entry_date": entry["entry_date"],
            "debit": sum_ore(to_double(line["debit_amount"] or 0) for line in lines),
            "credit": sum_ore(to_double(line["credit_amount"] or 0) for line in lines),
            "journal_entry_id": entry["id"],
            "voucher_label": format_voucher(entry, separator="-"),
            "opening_balance": entry["source_type"] == "opening_balance",
            "cancelled": entry["status"] == "reversed" or entry["reverses_id"] is not None,
          }
        )
  return settlement_account_drift(rows, as_of, cutover, SettlementFloors(floors_as_of, floors_cutover))
