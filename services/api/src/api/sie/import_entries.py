"""The opening balance and migration adjustment verifikat an SIE import books beside the file's own (validateIBBalance,
buildSIEOpeningBalanceEntry, buildSIEMigrationAdjustmentEntry and their helpers in src/lib/import/sie-import.ts).

Sums run in the doubles the TS used and amounts leave as Decimal; lines and entries are the engine's input as dicts."""

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_data.result_accounts import is_resultatkonto
from api.bookkeeping.line_balance import line_balance
from api.common.dates import today_iso_stockholm
from api.common.js_json import js_number
from api.dimensions.carry import DEFAULT_ACCUMULATING_DIMENSIONS, carries_object_balances, fetch_accumulating_dimensions, split_balance_lines
from api.money import ORE_ROUNDING_ACCOUNT, Number, from_double, js_round2, round_ore, round_ore_double, to_double
from api.sie.effective_balances import get_effective_object_opening_balances, get_effective_opening_balances, is_balance_sheet_account
from api.sie.object_balances import ObjectBalancePlan, plan_object_balances

ZERO: Final = Decimal(0)

type EntryLine = dict[str, Any]


def _line(account: str, amount: float, description: str) -> EntryLine:
  """A positive amount in debit, a negative one in credit."""
  return {
    "account_number": account,
    "debit_amount": from_double(amount) if amount > 0 else ZERO,
    "credit_amount": from_double(-amount) if amount < 0 else ZERO,
    "line_description": description,
  }


@dataclass(frozen=True, slots=True)
class IBBalance:
  lines: list[EntryLine]
  rounding_adjustment: Decimal
  """What the booked lines are off by. Anything but 0 is booked, one öre included: the import refuses any difference."""
  file_imbalance: Decimal
  """What the file's own #IB is off by, before mapping: an error in the source."""
  excluded_accounts_total: Decimal
  """The balances of accounts left out of the mapping, such as Fortnox's 0099: expected, and no error."""


def validate_ib_balance(parsed: Mapping[str, Any], account_map: Mapping[str, str]) -> IBBalance:
  """validateIBBalance: the mapped opening balance lines, and why they do not balance when they do not."""
  lines: list[EntryLine] = []
  total = excluded = 0.0
  for balance in get_effective_opening_balances(parsed)["balances"]:
    amount = to_double(balance["amount"])
    total += amount
    target = account_map.get(balance["account"])
    if not target:
      excluded += amount
    elif amount != 0:
      lines.append(_line(target, amount, f"IB {balance['account']}"))
  return IBBalance(lines, line_balance(lines).difference, js_round2(abs(total)), js_round2(excluded))


def build_split_opening_lines(
  balances: Sequence[Mapping[str, Any]], map_account: Callable[[str], str | None], plan: ObjectBalancePlan, describe: Callable[[str], str]
) -> list[EntryLine]:
  """buildSplitOpeningLines: each account's opening balance as one tagged line per object and an untagged remainder. An
  account with objects but no #IB of its own (a zero balance) still gets both. An unmapped account is left out whole, and
  one mapped onto a VAT account (26xx) is never split, whatever account it came from."""
  lines: list[EntryLine] = []
  pending = dict(plan.by_account)
  for balance in balances:
    source = balance["account"]
    target = map_account(source)
    if not target:
      continue
    parts = pending.pop(source, None)
    lines += map(dict, split_balance_lines(target, balance["amount"], parts if carries_object_balances(target) else None, describe(source)))
  for source, parts in pending.items():
    target = map_account(source)
    if target and carries_object_balances(target):
      lines += map(dict, split_balance_lines(target, 0, parts, describe(source)))
  return lines


def build_sie_opening_balance_entry(
  fiscal_period_id: str,
  parsed: Mapping[str, Any],
  account_map: Mapping[str, str],
  rounding_adjustment: Number,
  voucher_series: str,
  difference_account: str,
  object_rows: Sequence[Mapping[str, Any]] | None = None,
  accumulating: Collection[str] | None = None,
) -> dict[str, Any] | None:
  """buildSIEOpeningBalanceEntry: the opening balance verifikat, or None when there is nothing to book.

  `rounding_adjustment` (validate_ib_balance) goes to `difference_account`, the legal form's result closing account: it is
  almost always last year's result, which the source system never carried. `voucher_series` is one the file does not use,
  or the entry would take a number of the file's own (issue #1882). `object_rows` and `accumulating` split the accounts per
  project (issue #3313); left out, they are the file's own rows under the SIE convention that projekt accumulates."""
  effective = get_effective_opening_balances(parsed)
  if not effective["balances"]:
    return None
  plan = plan_object_balances(
    get_effective_object_opening_balances(parsed).rows if object_rows is None else object_rows,
    DEFAULT_ACCUMULATING_DIMENSIONS if accumulating is None else accumulating,
  )
  lines = build_split_opening_lines(effective["balances"], account_map.get, plan, lambda account: f"IB {account}")
  if not lines:
    return None
  adjustment = to_double(rounding_adjustment)
  if adjustment != 0:
    lines.append(_line(difference_account, -adjustment, f"Avrundningsdifferens vid SIE-import, {js_number(adjustment)} SEK"))
  # A derived opening balance says so on the verifikat itself (BFNAR 2013:2, behandlingshistorik).
  derived = " (härledda från föregående års utgående balans)" if effective["derivedFromPriorYearUB"] else ""
  start = parsed["stats"].get("fiscalYearStart")
  return {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": today_iso_stockholm() if start is None else start,
    "description": f"Ingående balanser från SIE-import{derived}",
    "source_type": "opening_balance",
    "voucher_series": voucher_series,
    "lines": lines,
  }


async def resolve_accumulating_dimensions(session: AsyncSession, company_id: UUID) -> frozenset[str]:
  """resolveAccumulatingDimensions: a failed read falls back to the SIE convention rather than drop every project tag."""
  try:
    return await fetch_accumulating_dimensions(session, company_id)
  except RuntimeError:
    return DEFAULT_ACCUMULATING_DIMENSIONS


def result_closing_movements_of(entries: Sequence[Mapping[str, Any]], fiscal_year_end: str | None, result_account: str) -> dict[str, Decimal]:
  """resultClosingMovementsOf: the net (debit - credit) per account of the file's resultatavslut: a verifikat on the year's
  last day whose every line is on a result account or on the form's årets resultat account, with both present."""
  net: dict[str, float] = {}
  if not fiscal_year_end:
    return {}
  for entry in entries:
    if entry["date"] != fiscal_year_end:
      continue
    accounts = [line["account_number"] for line in entry["lines"]]
    closes = result_account in accounts and any(map(is_resultatkonto, accounts))
    if not closes or not all(account == result_account or is_resultatkonto(account) for account in accounts):
      continue
    for line in entry["lines"]:
      account = line["account_number"]
      net[account] = round_ore_double(net.get(account, 0.0) + (to_double(line["debit_amount"] or 0) - to_double(line["credit_amount"] or 0)))
  return {account: from_double(amount) for account, amount in net.items()}


def movements_before_result_closing(
  expected: Mapping[str, Number], imported: Mapping[str, Number], result_closing: Mapping[str, Number]
) -> Mapping[str, Number]:
  """movementsBeforeResultClosing: the imported movements to compare with #RES. When the file's #RES is the result before
  its resultatavslut (#RES plus the closing line is zero on every result account the closing touches), the movements less
  the closing; otherwise (a #RES written after it, or a closing through 8999 it already contains) as they are."""
  closing = {
    account: to_double(amount) for account, amount in result_closing.items() if not is_balance_sheet_account(account) and abs(to_double(amount)) >= 0.005
  }
  if not closing or any(abs(round_ore_double(to_double(expected.get(account, 0)) + amount)) >= 0.005 for account, amount in closing.items()):
    return imported
  return {**imported, **{account: round_ore(to_double(imported.get(account, 0)) - amount) for account, amount in closing.items()}}


@dataclass(frozen=True, slots=True)
class MigrationAdjustment:
  input: dict[str, Any] | None = None
  delta_accounts: int = 0
  warnings: list[str] = field(default_factory=list)


def _expected_movements(parsed: Mapping[str, Any], account_map: Mapping[str, str], warnings: list[str]) -> dict[str, float]:
  """What the year moved per target account by the file's own balances: #UB less the opening balance on a balance sheet
  account, #RES on a result account."""
  expected: dict[str, float] = {}

  def add(balances: Sequence[Mapping[str, Any]], record: str, sign: int) -> None:
    for balance in balances:
      source, target = balance["account"], account_map.get(balance["account"])
      if not target:
        continue
      if is_balance_sheet_account(target) == (record == "#RES"):
        kind, statement = ("Balanskonto", "balansräkning") if record == "#RES" else ("P&L-konto", "resultaträkning")
        warnings.append(f"{kind} {source} (→{target}) förekommer i {record}: ignoreras för {statement}")
        continue
      expected[target] = expected.get(target, 0.0) + sign * to_double(balance["amount"])

  add(get_effective_opening_balances(parsed)["balances"], "#IB", -1)
  add([balance for balance in parsed["closingBalances"] if balance["yearIndex"] == 0], "#UB", 1)
  add([balance for balance in parsed["resultBalances"] if balance["yearIndex"] == 0], "#RES", 1)
  return expected


def build_sie_migration_adjustment_entry(
  fiscal_period_id: str,
  parsed: Mapping[str, Any],
  account_map: Mapping[str, str],
  imported_movements: Mapping[str, Number],
  skipped_details: Sequence[Mapping[str, Any]],
  skipped_count: int | None = None,
  result_closing: Mapping[str, Number] | None = None,
) -> MigrationAdjustment:
  """buildSIEMigrationAdjustmentEntry: the omföringsverifikation that brings the imported movements to the file's closing
  balances when verifikat were left out, one line per account that differs (BFL 1999:1078 and BFNAR 2013:2: a correction is
  a verifikat that says what it is). `imported_movements` is the net per target account; `result_closing` that of the file's
  resultatavslut (result_closing_movements_of), without which a #RES written before it would book the year's result a second
  time (crm#1727)."""
  if not any(balance["yearIndex"] == 0 for balance in (*parsed["closingBalances"], *parsed["resultBalances"])):
    return MigrationAdjustment()
  skipped = len(skipped_details) if skipped_count is None else skipped_count
  warnings: list[str] = []
  expected = _expected_movements(parsed, account_map, warnings)
  imported = movements_before_result_closing(expected, imported_movements, result_closing or {})

  lines: list[EntryLine] = []
  for account in dict.fromkeys([*expected, *imported]):
    delta = round_ore_double(expected.get(account, 0.0) - to_double(imported.get(account, 0)))
    if abs(delta) >= 0.01:
      lines.append(_line(account, delta, f"Justering konto {account}: delta {js_number(delta)} SEK från {skipped} exkl. verifikationer"))
  if not lines:
    return MigrationAdjustment(warnings=warnings)

  delta_accounts = len(lines)
  difference = to_double(line_balance(lines).difference)
  if difference != 0:
    lines.append(_line(ORE_ROUNDING_ACCOUNT, -difference, "Öresutjämning omföringsverifikation"))

  first_id, last_id = _ends([detail["voucherId"] for detail in skipped_details])
  first_date, last_date = _ends(sorted(detail["date"] for detail in skipped_details))
  end = parsed["stats"].get("fiscalYearEnd")
  entry = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": today_iso_stockholm() if end is None else end,
    "description": (
      f"Omföringsverifikation: justering för {skipped} exkluderade verifikationer ({first_id}-{last_id}, {first_date}-{last_date}) vid SIE-import"
    ),
    "source_type": "import",
    "voucher_series": "M",
    "lines": lines,
  }
  return MigrationAdjustment(entry, delta_accounts, warnings)


def _ends(values: Sequence[str]) -> tuple[str, str]:
  return (values[0] or "?", values[-1] or "?") if values else ("?", "?")
