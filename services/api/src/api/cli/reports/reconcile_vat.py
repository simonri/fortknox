"""vat_vs_26xx of reports.script.01: the momsrapport's ruta 49 against the movement on the moms accounts, per redovisningsperiod."""

from bisect import bisect_left
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, cast

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import fetch_lines_by_entry_ids
from api.cli.reports.reconcile_repository import ReconcileRepository
from api.cli.reports.reconcile_types import ZERO, CompanyBooks, Line, off, total
from api.money import round_ore
from api.reports.period_dates import calculate_period_dates
from api.reports.vat_accounts import ACCOUNT_RUTA
from api.reports.vat_declaration import RUTA_49_TERMS, VatDeclarationLedger, load_vat_declaration_ledger, rutor_from_totals, vat_accounts_without_ruta
from api.reports.vat_revenue_accounts import DynamicVatAccounts
from api.vat.moms_box_mapping import is_declaration_vat_account

_RUTA_49_BOXES = frozenset(box for box, _ in RUTA_49_TERMS)
_LINE_COLUMNS = "id, journal_entry_id, account_number, debit_amount, credit_amount"

type Totals = dict[str, dict[str, Decimal]]


@dataclass(frozen=True, slots=True)
class VatPeriod:
  start: str
  end: str
  label: str


@dataclass(frozen=True, slots=True)
class OpeningChains:
  """Every balance IB (no class 3-8 line) plus the stornos and rättelser of it, each with its root."""

  root_of: dict[str, str]
  entries: dict[str, dict[str, Any]]
  lines: list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class LeftOut:
  """Entries the declaration leaves out by rule, independent of its SQL."""

  chains: OpeningChains
  kontantmetod_reversals: set[str]
  posted_closings: set[str]


def ruta49_accounts(dynamic: DynamicVatAccounts) -> set[str]:
  """Accounts whose balance reaches ruta 49 for this company."""
  fixed = {account for account, mapping in ACCOUNT_RUTA.items() if account not in dynamic["explicitAccounts"] and mapping["box"] in _RUTA_49_BOXES}
  return fixed | {account for account, mapping in dynamic["mappingByAccount"].items() if mapping["box"] in _RUTA_49_BOXES}


def vat_periods(moms_period: str, periods: list[dict[str, Any]], dates: Iterable[str]) -> list[VatPeriod]:
  """The redovisningsperioder the books span; of the monthly and quarterly ones, those with a verifikat, which alone can carry VAT."""
  ordered = sorted(dates)
  if not periods or not ordered:
    return []
  if moms_period == "yearly":
    return [VatPeriod(p["period_start"], p["period_end"], f"helår {p['period_start']}..{p['period_end']}") for p in periods]
  kind = cast(Literal["monthly", "quarterly"], moms_period)
  months = 1 if kind == "monthly" else 3
  first, last = periods[0]["period_start"], periods[-1]["period_end"]
  year, period = int(first[:4]), (int(first[5:7]) - 1) // months + 1
  out: list[VatPeriod] = []
  while True:
    start, end = calculate_period_dates(kind, year, period)
    if start > last:
      return out
    at = bisect_left(ordered, start)
    if at < len(ordered) and ordered[at] <= end:
      out.append(VatPeriod(start, end, f"{kind} {start}..{end}"))
    year, period = (year, period + 1) if period < 12 // months else (year + 1, 1)


def _is_business(account: str) -> bool:
  """A sale or a purchase books a result account; a momsredovisning (alone or combined with other balance reclassifications) does
  not, öresavrundning on 3740 aside."""
  return account[:1] in ("3", "4", "5", "6", "7") and account != "3740"


def _is_settlement_account(account: str) -> bool:
  return "2650" <= account <= "2659"


async def _opening_chains(session: AsyncSession, repository: ReconcileRepository, books: CompanyBooks) -> OpeningChains:
  ib_lines = await fetch_lines_by_entry_ids(session, [e["id"] for e in books.ib_entries], _LINE_COLUMNS)
  with_result_line = {str(line["journal_entry_id"]) for line in ib_lines if line["account_number"][:1] in ("3", "4", "5", "6", "7", "8")}
  root_of: dict[str, str] = {}
  entries: dict[str, dict[str, Any]] = {}
  for e in books.ib_entries:
    if e["id"] not in with_result_line:
      root_of[e["id"]] = e["id"]
      entries[e["id"]] = e
  frontier = list(root_of)
  while frontier:
    parents, found = set(frontier), []
    for child in await repository.chain_children(books.company["id"], frontier):
      if child["source_type"] == "opening_balance" or child["id"] in root_of:
        continue
      parent = child["reverses_id"] if child["reverses_id"] in parents else child["correction_of_id"]
      if not parent:
        continue
      root_of[child["id"]] = root_of.get(parent, parent)
      entries[child["id"]] = child
      found.append(child["id"])
    frontier = found
  return OpeningChains(root_of, entries, await fetch_lines_by_entry_ids(session, list(root_of), _LINE_COLUMNS))


async def check_vat(session: AsyncSession, repository: ReconcileRepository, books: CompanyBooks) -> None:
  company_id = books.company["id"]
  all_lines = [line for lines in books.lines_by_period.values() for line in lines]
  closing_ids = [p["closing_entry_id"] for p in books.periods if p["closing_entry_id"]]
  left_out = LeftOut(
    chains=await _opening_chains(session, repository, books),
    kontantmetod_reversals=await repository.kontantmetod_reversal_ids(company_id),
    posted_closings=await repository.posted_ids(company_id, closing_ids) if closing_ids else set(),
  )
  lines_by_entry: dict[str, list[Line]] = {}
  for line in all_lines:
    lines_by_entry.setdefault(line.entry_id, []).append(line)
  dates = [*(line.date for line in all_lines), *(e["entry_date"] for e in left_out.chains.entries.values())]
  for vat_period in vat_periods(books.company["moms_period"] or "", books.periods, dates):
    ledger = await load_vat_declaration_ledger(session, company_id, vat_period.start, vat_period.end)
    in_period = [line for line in all_lines if vat_period.start <= line.date <= vat_period.end]
    _check_period(books, vat_period, ledger, in_period, lines_by_entry, left_out)


def _add(totals: Totals, account: str, debit: Decimal, credit: Decimal) -> None:
  t = totals.setdefault(account, {"debit": ZERO, "credit": ZERO})
  t["debit"] += debit
  t["credit"] += credit


def _counted_opening_balances(vat_period: VatPeriod, ledger: VatDeclarationLedger, chains: OpeningChains) -> Totals:
  """Counted opening balances: in the declaration, not movement."""
  counted_roots = {str(e["id"]) for e in ledger["counted_opening_balances"]}
  totals: Totals = {}
  for line in chains.lines:
    entry_id = str(line["journal_entry_id"])
    entry = chains.entries[entry_id]
    if vat_period.start <= entry["entry_date"] <= vat_period.end and entry["status"] in ("posted", "reversed") and chains.root_of[entry_id] in counted_roots:
      _add(totals, line["account_number"], *(Decimal(str(line[side] or 0)) for side in ("debit_amount", "credit_amount")))
  return totals


def _warning_diffs(
  ledger: VatDeclarationLedger, contributing: set[str], unmapped: Mapping[str, Decimal], ib_totals: Totals
) -> tuple[list[str], list[dict[str, Any]]]:
  """The momsrapport's own warning (VAT_ACCOUNT_WITHOUT_RUTA) must name exactly the moms accounts the ledger shows outside every
  ruta, with the same amounts on the account's own side, counted IB included. Answers the accounts warned of and the disagreements."""
  outside = dict(unmapped)
  for account, t in ib_totals.items():
    if is_declaration_vat_account(account) and account not in contributing:
      outside[account] = outside.get(account, ZERO) + t["credit"] - t["debit"]
  warned = {a["account_number"]: a["amount"] for a in vat_accounts_without_ruta(ledger["totals"], ledger["dynamic_vat_accounts"])}
  diffs = []
  for account in dict.fromkeys([*outside, *warned]):
    net = outside.get(account, ZERO)
    in_ledger, in_warning = round_ore(net if account < "2640" else -net), warned.get(account, ZERO)
    if off(in_ledger - in_warning):
      diffs.append({"account": account, "ledger": in_ledger, "warned": in_warning})
  return list(warned), diffs


def _check_period(
  books: CompanyBooks, vat_period: VatPeriod, ledger: VatDeclarationLedger, in_period: list[Line], lines_by_entry: dict[str, list[Line]], left_out: LeftOut
) -> None:
  ruta49 = ledger["rutor"]["ruta49"]
  contributing = ruta49_accounts(ledger["dynamic_vat_accounts"])
  shaped = {str(e["id"]) for e in ledger["settlement_shaped_entries"]}

  counted: Totals = {}
  excluded = dict.fromkeys(("tagged_settlement", "shaped_settlement", "kontantmetod_reversal", "closing_entry", "opening_balance"), ZERO)
  unmapped: dict[str, Decimal] = {}
  on_2650_business = ZERO
  impure_shaped: list[dict[str, Any]] = []

  def excluded_as(line: Line) -> str | None:
    if line.source_type == "vat_settlement":
      return "tagged_settlement"
    if line.entry_id in left_out.chains.root_of:
      return "opening_balance"
    if line.entry_id in left_out.kontantmetod_reversals:
      return "kontantmetod_reversal"
    if line.entry_id in left_out.posted_closings:
      return "closing_entry"
    return "shaped_settlement" if line.entry_id in shaped else None

  seen_shaped: set[str] = set()
  for line in in_period:
    entry_lines = lines_by_entry[line.entry_id]
    reason = excluded_as(line)
    if reason:
      if is_declaration_vat_account(line.account):
        excluded[reason] += line.net
      if reason == "shaped_settlement" and line.entry_id not in seen_shaped:
        seen_shaped.add(line.entry_id)
        foreign = list(dict.fromkeys(x.account for x in entry_lines if _is_business(x.account)))
        if foreign:
          impure_shaped.append(
            {
              "id": line.entry_id,
              "ruta49_effect": round_ore(total(x.net for x in entry_lines if x.account in contributing)),
              "result_accounts_net": round_ore(total(x.net for x in entry_lines if _is_business(x.account))),
              "accounts": foreign[:8],
            }
          )
      continue
    _add(counted, line.account, line.debit, line.credit)
    if line.account in contributing:
      continue
    if _is_settlement_account(line.account):
      reclassified = any(x.account in ("1650", "1630") for x in entry_lines)
      if not reclassified and any(_is_business(x.account) for x in entry_lines):
        on_2650_business += line.net
    elif is_declaration_vat_account(line.account):
      unmapped[line.account] = unmapped.get(line.account, ZERO) + line.net

  ib_totals = _counted_opening_balances(vat_period, ledger, left_out.chains)
  movement49 = rutor_from_totals(counted, ledger["dynamic_vat_accounts"])["ruta49"]
  ib49 = rutor_from_totals(ib_totals, ledger["dynamic_vat_accounts"])["ruta49"]
  residual = round_ore(ruta49 - movement49 - ib49)
  unmapped_total = round_ore(total(unmapped.values()))
  impure_total = round_ore(total(x["result_accounts_net"] for x in impure_shaped))
  warned, warning_diffs = _warning_diffs(ledger, contributing, unmapped, ib_totals)

  causes = [
    cause
    for cause, found in (
      ("unexplained", off(residual)),
      ("vat_warning_disagrees_with_ledger", bool(warning_diffs)),
      ("vat_on_account_outside_rutor", off(unmapped_total)),
      ("vat_booked_on_2650_in_business_verifikat", off(on_2650_business)),
      ("mixed_momsredovisning_verifikat_dropped_whole", off(impure_total)),
      ("opening_balance_counted_as_period_vat", off(ib49)),
    )
    if found
  ]
  if not causes:
    return
  amount = next((x for x in (residual, unmapped_total, on_2650_business, impure_total) if off(x)), ib49)
  fiscal = next((p for p in books.periods if p["period_start"] <= vat_period.start <= p["period_end"]), None)
  books.find(
    fiscal,
    "vat_vs_26xx",
    "+".join(causes),
    amount,
    {
      "ruta49": ruta49,
      "movement_ruta49_accounts": round_ore(movement49),
      "counted_opening_balance": round_ore(ib49),
      "residual": residual,
      "unmapped_26xx": {account: round_ore(net) for account, net in unmapped.items() if off(net)},
      "on_2650_in_business_verifikat": round_ore(on_2650_business),
      "warned_accounts": warned,
      "warning_diffs": warning_diffs,
      "dropped_business_verifikat": impure_shaped[:20],
      "excluded_26xx": {reason: round_ore(net) for reason, net in excluded.items()},
      "shaped_entries": len(ledger["settlement_shaped_entries"]),
    },
    label=vat_period.label,
  )
