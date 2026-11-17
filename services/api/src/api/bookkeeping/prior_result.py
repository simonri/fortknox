"""Year-end guards on the form's "årets resultat" account and the prior result carried onto it (port of
lib/core/bookkeeping/prior-result-guard.ts and prior-result-carry.ts, both whole; ported early by bookkeeping.api.01
for the year-end service).

Aktiebolag 2099, ideell förening 2069; an enskild firma closes straight into 2010 and has no such account. BAS: the
account only ever holds the current year's result; last year's result is moved off at year start and disposed after
the annual meeting. Amounts are the TS's doubles, credit-positive, öre-rounded with roundOre.
"""

import math
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.companies.entity_type import EntityType, result_closing_accounts, retained_result_account
from api.money import round_ore_double
from api.reports import service as reports

ORE_TOLERANCE = 0.005


def _num(value: Any) -> float:
  """`Number(x)` for a PostgREST numeric (a number or numeric text)."""
  if value is None:
    return 0.0
  try:
    return float(value)
  except (TypeError, ValueError):
    return math.nan


def _sign(x: float) -> float:
  """`Math.sign`."""
  if math.isnan(x):
    return math.nan
  return 1.0 if x > 0 else -1.0 if x < 0 else 0.0


# ── prior-result-guard.ts ──────────────────────────────────────────────────────────────────────────────────────────


def result_account_leftover(rows: list[dict[str, Any]], result_account: str) -> float:
  """Balance on the result account before the closing entry, credit-positive (0 within ORE_TOLERANCE or absent)."""
  row = next((r for r in rows if r["account_number"] == result_account), None)
  if row is None:
    return 0
  net = round_ore_double(_num(row["closing_credit"]) - _num(row["closing_debit"]))
  return 0 if abs(net) < ORE_TOLERANCE else net


def remaining_carry(ib_net: float, hand_booked_net: float) -> float:
  """How much of the carried-in prior result the automatic omföring still has to move, given the dispositions already
  booked by hand: 0 when they moved all or more of it, never more than was carried in."""
  if abs(ib_net) < ORE_TOLERANCE:
    return 0
  remaining = round_ore_double(ib_net + hand_booked_net)
  if abs(remaining) < ORE_TOLERANCE:
    return 0
  if _sign(remaining) != _sign(ib_net):
    return 0
  if abs(remaining) > abs(ib_net):
    return ib_net
  return remaining


def over_moved_carry(ib_net: float, hand_booked_net: float) -> float:
  """How much MORE than the carried-in prior result the dispositions moved off, credit-positive (opposite sign to
  ib_net); 0 when they moved at most what was carried in."""
  if abs(ib_net) < ORE_TOLERANCE:
    return 0
  left = round_ore_double(ib_net + hand_booked_net)
  if abs(left) < ORE_TOLERANCE or _sign(left) == _sign(ib_net):
    return 0
  return left


def _is_arets_resultat_account(account: str) -> bool:
  """BAS 899x, Årets resultat: where an owner closes the year's result by hand."""
  return "8990" <= account <= "8999"


def result_account_residual(rows: list[dict[str, Any]], result_account: str) -> float:
  """What the result account holds besides this year's result, credit-positive (0 within ORE_TOLERANCE): its balance
  before the closing entry less the year's result already closed onto it by hand through 899x."""
  net = 0.0
  for row in rows:
    if row["account_number"] == result_account or _is_arets_resultat_account(row["account_number"]):
      net += _num(row["closing_credit"]) - _num(row["closing_debit"])
  residual = round_ore_double(net)
  return 0 if abs(residual) < ORE_TOLERANCE else residual


def over_disposed_amount(over_moved: float, residual: float) -> float:
  """The prior result moved off the result account more than it was, as far as the account still shows it,
  credit-positive; 0 unless both signals agree in sign. The smaller of the two is the excess."""
  if over_moved == 0 or residual == 0 or _sign(over_moved) != _sign(residual):
    return 0
  return residual if abs(residual) < abs(over_moved) else over_moved


@dataclass
class CarryEntry:
  """One live journal entry in the period, with its lines on the equity accounts."""

  source_type: str | None
  voucher: str
  lines: list[dict[str, Any]] = field(default_factory=list)


# Entries the year-end machinery writes that never dispose of a carried result.
_NOT_A_DISPOSITION = frozenset({"opening_balance", "year_end", "storno"})


def moved_off_carry(entries: list[CarryEntry], result_account: str, disposition_accounts: list[str], ib_net: float) -> dict[str, Any]:
  """{net, vouchers}: credit-positive amount the period's live entries moved off the carried-in prior result (the
  automatic omföring and hand-booked dispositions touching a disposition account); only result-account lines that go
  against the carry count."""
  if abs(ib_net) < ORE_TOLERANCE:
    return {"net": 0, "vouchers": []}
  net = 0.0
  vouchers: list[str] = []
  for entry in entries:
    if (entry.source_type or "") in _NOT_A_DISPOSITION:
      continue
    is_omforing = entry.source_type == "result_appropriation"
    if not is_omforing and not any(line["account_number"] in disposition_accounts for line in entry.lines):
      continue
    moved = 0.0
    for line in entry.lines:
      if line["account_number"] != result_account:
        continue
      # A profit is carried as a credit and moved off with a debit; a loss the other way.
      moved += -_num(line["debit_amount"]) if ib_net > 0 else _num(line["credit_amount"])
    if abs(moved) >= ORE_TOLERANCE:
      net += moved
      vouchers.append(entry.voucher)
  return {"net": round_ore_double(net), "vouchers": vouchers}


# ── prior-result-carry.ts ──────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class PriorResultCarry:
  # The form's "årets resultat" account (aktiebolag 2099, ideell förening 2069).
  result_account: str
  result_account_name: str
  # Where a prior result is carried at year start (2098 / 2068).
  prior_result_account: str
  # Balanserat resultat (2091 / 2067).
  retained_account: str
  # The prior result on the result account's ingående balans, credit-positive.
  ib_net: float
  # What is still carried after the automatic omföring and hand-booked dispositions.
  remaining: float
  # What the dispositions moved beyond the carry (opposite sign to ib_net); 0 when they did not.
  over_moved: float
  # Vouchers (e.g. "A12") that moved part or all of it.
  moved_by: list[str]


async def prior_result_carry(session: AsyncSession, company_id: UUID | str, period: dict[str, Any], entity_type: EntityType) -> PriorResultCarry | None:
  """The prior result carried into `period` ({id, period_start, opening_balance_entry_id}) on the form's result
  account, and how much of it is still there. None for forms that close straight into equity."""
  accounts = result_closing_accounts(entity_type)
  if not accounts["priorYearCarry"]:
    return None
  # The result account from the period's INGÅENDE BALANS only (credit - debit, positive for a profit).
  opening = await reports.get_opening_balances(session, company_id, period)
  ib = opening["balances"].get(accounts["closing"])
  ib_net = round_ore_double(_num(ib["credit"]) - _num(ib["debit"])) if ib else 0
  return await carry_after_dispositions(session, company_id, period["id"], entity_type, ib_net)


async def carry_after_dispositions(
  session: AsyncSession, company_id: UUID | str, period_id: str | None, entity_type: EntityType, ib_net: float
) -> PriorResultCarry | None:
  """The carry `ib_net` into `period_id` after the dispositions already booked there. `period_id` None: the period
  does not exist yet, so nothing in it has moved the carry."""
  accounts = result_closing_accounts(entity_type)
  prior = accounts["priorYearCarry"]
  if not prior:
    return None
  retained = retained_result_account(entity_type)
  closing = str(accounts["closing"])
  base = {
    "result_account": closing,
    "result_account_name": str(accounts["closingName"]),
    "prior_result_account": prior,
    "retained_account": retained,
  }
  if abs(ib_net) < ORE_TOLERANCE:
    return PriorResultCarry(**base, ib_net=0, remaining=0, over_moved=0, moved_by=[])

  disposition_accounts = [a for a in dict.fromkeys([prior, retained]) if a != closing]
  entries = await _fetch_carry_entries(session, company_id, period_id, [closing, *disposition_accounts]) if period_id else []
  moved = moved_off_carry(entries, closing, disposition_accounts, ib_net)
  return PriorResultCarry(
    **base,
    ib_net=ib_net,
    remaining=remaining_carry(ib_net, moved["net"]),
    over_moved=over_moved_carry(ib_net, moved["net"]),
    moved_by=moved["vouchers"],
  )


async def _fetch_carry_entries(session: AsyncSession, company_id: UUID | str, period_id: str, accounts: list[str]) -> list[CarryEntry]:
  """Live (posted) entries in the period with their lines on `accounts`, one item per entry. One join, where the TS
  went through fetchEntryLines (two reads, only to avoid a PostgREST LATERAL plan); lines in its line-id order."""
  rows = (
    (
      await session.execute(
        text("""
          SELECT l.journal_entry_id, l.account_number, l.debit_amount, l.credit_amount,
                 e.source_type, e.voucher_series, e.voucher_number
            FROM journal_entry_lines l
            JOIN journal_entries e ON e.id = l.journal_entry_id
           WHERE e.company_id = :c AND e.fiscal_period_id = CAST(:p AS text)::uuid AND e.status = 'posted'
             AND l.account_number = ANY(:accounts)
           ORDER BY l.id
        """),
        {"c": str(company_id), "p": str(period_id), "accounts": accounts},
      )
    )
    .mappings()
    .all()
  )
  by_entry: dict[str, CarryEntry] = {}
  for raw in rows:
    line = pg_row(raw)
    entry = by_entry.get(line["journal_entry_id"])
    if entry is None:
      series = line["voucher_series"] if line["voucher_series"] is not None else ""
      number = line["voucher_number"] if line["voucher_number"] is not None else ""
      entry = CarryEntry(source_type=line["source_type"], voucher=f"{series}{number}")
      by_entry[line["journal_entry_id"]] = entry
    entry.lines.append({"account_number": line["account_number"], "debit_amount": line["debit_amount"], "credit_amount": line["credit_amount"]})
  return list(by_entry.values())
