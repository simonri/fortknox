"""The kassaflödesanalys of K3 chapter 7 (BFNAR 2012:1 as amended by BFNAR 2025:3), the indirect method from rörelseresultat (port
of src/lib/reports/kassaflodesanalys-statement.ts):

- interest received, interest paid and dividends received are lines of the löpande verksamhet (7.14, 7.15), each adjusted for
  accrued interest; dividends paid are financing (7.16); income tax paid is one löpande line (7.17);
- investing and financing flows are gross by kind (7.11), netted only for checkräkningskredit and kortfristiga placeringar
  (7.12 b);
- exchange differences on likvida medel stand outside the three categories (7.13);
- likvida medel are 19xx less spärrade bankmedel (1974), with koncernkonto (1960) from years starting 2026 (7.4).

Every account is in exactly one bucket and every reclassification is a matched pair, so the categories and the exchange
difference add up to the change in likvida medel; a mismatch means postings in the period that do not balance.
"""

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, NamedTuple

from api.accounts.bas_data.accumulated_contra_accounts import is_accumulated_contra_account
from api.accounts.bas_data.result_accounts import is_arets_resultat_account
from api.money import round_ore
from api.reports.cash_flow_evidence import VoucherMovements
from api.reports.cash_flow_tax import CashFlowTaxBridge, is_cash_flow_tax_bridge_account

type Row = Mapping[str, Any]
type Definition = Mapping[str, Any]
"""What counts as likvida medel: {account_prefixes, koncernkonto_included, excluded_accounts, extra_accounts}."""

_ZERO = Decimal(0)
KINDS = ("immateriella", "materiella", "finansiella")
_KONCERNKONTO = "1960"
_SPARRADE_BANKMEDEL = "1974"
_KONCERNKONTO_RULE_FROM = "2026-01-01"  # 7.4 second paragraph, for years starting after 2025-12-31.
_FINANCIAL_ASSET_WRITE_DOWNS = frozenset(("1318", "1328", "1332", "1334", "1337", "1342", "1344", "1347", "1358", "1369", "1389"))
# Exchange-difference accounts a revaluation of likvida medel is booked against.
_CASH_FX = ("396", "796", "833")

# The first rule that matches decides, in all three tables.
type Rules = tuple[tuple[tuple[str, ...], str], ...]
_FINANCIAL: Rules = (
  # Emissionsinsatser bring no cash: the holding grows instead.
  (tuple(f"{head}{last}" for head in ("801", "811", "821") for last in "6789"), "finansiella"),
  (("801", "811", "821", "834"), "erhallen_utdelning"),
  (("8255",), "ovriga_finansiella_poster"),  # Avkastningsskatt: a tax paid.
  (("825", "826", "831", "836"), "erhallen_ranta"),
  (("8412",), "justeringar"),  # The interest share of the pension cost: the provision grows instead.
  (("840", "841", "842", "844", "846", "848"), "erlagd_ranta"),
  # Exchange differences and value changes follow the item they revalue.
  (("823",), "finansiella"),
  (("833",), "rorelsefordringar"),
  (("843", "845"), "lan"),
  (("802", "803", "807", "808", "812", "813", "817", "818", "822", "824", "827", "828", "829"), "finansiella"),
  (("832", "835", "837", "838"), "kortfristiga_placeringar"),
  (("8",), "ovriga_finansiella_poster"),
)
_BALANCE: Rules = (
  (("14",), "varulager"),
  # 1690: an emission booked before it is paid nets to zero.
  (("169", "2081", "2082", "2083", "2084", "2087", "2097"), "nyemission"),
  (("174",), "erlagd_ranta"),
  (("176",), "erhallen_ranta"),
  (("15", "16", "17"), "rorelsefordringar"),
  (("10",), "immateriella"),
  (("11", "12"), "materiella"),
  (("13",), "finansiella"),
  (("18",), "kortfristiga_placeringar"),
  (("2093",), "tillskott"),
  # With 2898 the result transfer and a dividend decision net to zero, so only the payment remains.
  (("20", "2898"), "eget_kapital"),
  (("233", "248"), "checkrakningskredit"),
  (("23", "241", "284"), "lan"),
  (("296",), "erlagd_ranta"),
  (("24", "26", "27", "28", "29"), "rorelseskulder"),
)
# Items inside rörelseresultat whose cash belongs to investering: (kind, justering).
_DEPRECIATION, _REALISED = "avskrivningar_nedskrivningar", "realisationsresultat"
_TRANSFERS: tuple[tuple[tuple[str, ...], tuple[str, str]], ...] = (
  (("781", "771", "776"), ("immateriella", _DEPRECIATION)),
  (("78", "772", "773", "777", "778"), ("materiella", _DEPRECIATION)),
  (("3971", "7971"), ("immateriella", _REALISED)),
  (("397", "797"), ("materiella", _REALISED)),
)


def first_match[T](account: str, rules: Iterable[tuple[tuple[str, ...], T]]) -> T | None:
  return next((value for prefixes, value in rules if account.startswith(prefixes)), None)


def likvida_medel_definition(period_start: str, extra_accounts: Sequence[str] = ()) -> dict[str, Any]:
  """likvidaMedelDefinition for a year starting on `period_start`. The comparative year uses the current year's."""
  koncernkonto = period_start >= _KONCERNKONTO_RULE_FROM
  return {
    "account_prefixes": ["19", *extra_accounts],
    "koncernkonto_included": koncernkonto,
    "excluded_accounts": [_SPARRADE_BANKMEDEL] if koncernkonto else [_KONCERNKONTO, _SPARRADE_BANKMEDEL],
    "extra_accounts": list(extra_accounts),
  }


def _is_likvida_medel(account: str, definition: Definition) -> bool:
  return account.startswith(tuple(definition["account_prefixes"])) and not account.startswith(tuple(definition["excluded_accounts"]))


def is_accumulated_contra(account: str) -> bool:
  """Accumulated depreciation and write-downs: the contras of groups 10-12 and the nedskrivning accounts of group 13."""
  return is_accumulated_contra_account(account) or account[:4] in _FINANCIAL_ASSET_WRITE_DOWNS


def _classify(account: str, definition: Definition) -> str:
  if _is_likvida_medel(account, definition):
    return "likvida_medel"
  if account.startswith(_SPARRADE_BANKMEDEL):
    return "sparrade_bankmedel"
  if account.startswith("19"):  # Koncernkonto before 2026: a receivable on the group.
    return "rorelsefordringar"
  if is_cash_flow_tax_bridge_account(account):
    return "tax"
  if account.startswith(("882", "883")):
    return "koncernbidrag"
  # Bokslutsdispositioner against obeskattade reserver, avsättningar against their expense, deferred tax against 2240/1370.
  if account.startswith(("88", "894", "21", "22", "137")):
    return "justeringar"
  if is_arets_resultat_account(account):
    return "eget_kapital"
  if re.match(r"[3-7]", account):
    return "rorelseresultat"
  return first_match(account, _FINANCIAL) or first_match(account, _BALANCE) or "ovrigt"


def _acquisition_kind(account: str, bucket: str) -> str | None:
  """The kind an anskaffningsvärde account belongs to: its growth is an acquisition."""
  return bucket if bucket in KINDS and account.startswith(("10", "11", "12", "13")) and not is_accumulated_contra(account) else None


def debit_side_delta(row: Row) -> Decimal:
  """The change between IB and UB on the debit side; a line adds its negation."""
  return (row["closing_debit"] - row["closing_credit"]) - (row["opening_debit"] - row["opening_credit"])


def has_period_activity(rows: Iterable[Row]) -> bool:
  """hasPeriodActivity: a year holding only an opening balance (an import's first) has no flows to compare against."""
  return any(row["period_debit"] != 0 or row["period_credit"] != 0 for row in rows)


def needs_voucher_evidence(rows: Iterable[Row], definition: Definition) -> bool:
  """needsVoucherEvidence: whether the balances alone cannot give the gross flows: a loan or an asset kind moved both ways, or an
  exchange-difference account moved."""
  debited: set[str] = set()
  credited: set[str] = set()
  for row in rows:
    account = row["account_number"]
    if row["period_debit"] == 0 and row["period_credit"] == 0:
      continue
    if account.startswith(_CASH_FX):
      return True
    bucket = _classify(account, definition)
    key = "lan" if bucket == "lan" else _acquisition_kind(account, bucket)
    if key and row["period_debit"] != 0:
      debited.add(key)
    if key and row["period_credit"] != 0:
      credited.add(key)
  return not debited.isdisjoint(credited)


def _composition(rows: Iterable[Row], definition: Definition, side: str) -> dict[str, Decimal]:
  """Likvida medel by the parts 7.18 names, at the start ('opening') or end ('closing') of the year."""
  parts = dict.fromkeys(("kassamedel", "bank", "kortfristiga_placeringar", "koncernkonto", "total"), _ZERO)
  for row in rows:
    account = row["account_number"]
    if _is_likvida_medel(account, definition):
      balance = row[f"{side}_debit"] - row[f"{side}_credit"]
      part = first_match(account, _LIKVIDA_MEDEL_PARTS) or "bank"
      parts[part] += balance
      parts["total"] += balance
  return {part: round_ore(amount) for part, amount in parts.items()}


_LIKVIDA_MEDEL_PARTS: Rules = (
  (("191",), "kassamedel"),
  ((_KONCERNKONTO,), "koncernkonto"),
  (("195", "18"), "kortfristiga_placeringar"),
)


class _Evidence(NamedTuple):
  """What only the vouchers tell: the gross flows, and the exchange difference on likvida medel per account it was booked on."""

  acquisitions: Mapping[str, Decimal]
  loan_inflow: Decimal
  loan_outflow: Decimal
  cash_fx: Mapping[str, Decimal]


def _voucher_evidence(vouchers: Iterable[VoucherMovements], definition: Definition) -> _Evidence:
  acquisitions: dict[str, Decimal] = defaultdict(Decimal)
  cash_fx: dict[str, Decimal] = defaultdict(Decimal)
  inflow = outflow = _ZERO
  for voucher in vouchers:
    moved = [(account, net, _classify(account, definition)) for account, net in voucher.items() if net != 0]
    acquired: dict[str, Decimal] = defaultdict(Decimal)
    for account, net, bucket in moved:
      if kind := _acquisition_kind(account, bucket):
        acquired[kind] += net
    for kind, net in acquired.items():
      acquisitions[kind] += max(_ZERO, net)
    borrowed = -sum((net for _, net, bucket in moved if bucket == "lan"), _ZERO)
    inflow += max(_ZERO, borrowed)
    outflow += min(_ZERO, borrowed)
    # Likvida medel against nothing but exchange differences: a revaluation, or an exchange between currencies.
    sides = {"cash" if bucket == "likvida_medel" else "fx" if account.startswith(_CASH_FX) else "other" for account, _, bucket in moved}
    if sides == {"cash", "fx"}:
      for account, net, bucket in moved:
        if bucket != "likvida_medel":
          cash_fx[account] -= net
  return _Evidence(acquisitions, inflow, outflow, cash_fx)


def _balance_evidence(rows: Iterable[Row], definition: Definition) -> _Evidence:
  """The gross flows of a year whose balances moved one way only."""
  acquisitions: dict[str, Decimal] = defaultdict(Decimal)
  inflow = outflow = _ZERO
  for row in rows:
    bucket = _classify(row["account_number"], definition)
    if kind := _acquisition_kind(row["account_number"], bucket):
      acquisitions[kind] += row["period_debit"]
    if bucket == "lan":
      inflow += row["period_credit"]
      outflow -= row["period_debit"]
  return _Evidence(acquisitions, inflow, outflow, {})


def _gross_split(net: Decimal, inflow: Decimal, outflow: Decimal) -> tuple[Decimal, Decimal]:
  """grossSplit: the net on the side its sign points to when the evidence does not add up to it."""
  if round_ore(inflow + outflow) == round_ore(net):
    return round_ore(inflow), round_ore(outflow)
  return (round_ore(net), _ZERO) if net >= 0 else (_ZERO, round_ore(net))


def build_kassaflodesanalys_year(
  *,
  period_start: str,
  period_end: str,
  rows: Sequence[Row],
  tax: CashFlowTaxBridge,
  vouchers: Sequence[VoucherMovements] | None,
  definition: Definition,
) -> dict[str, Any]:
  """buildKassaflodesanalysYear: one year's `amounts` per line key, what the justeringar and likvida medel consist of, and the
  reconciliation. `vouchers` are those needs_voucher_evidence asked for, None otherwise."""
  cash_in: dict[str, Decimal] = defaultdict(Decimal)
  adjustments = dict.fromkeys((_DEPRECIATION, _REALISED, "orealiserade_kursdifferenser", "ovriga"), _ZERO)
  unclassified: list[str] = []
  for row in rows:
    account = row["account_number"]
    bucket = _classify(account, definition)
    contribution = -debit_side_delta(row)
    cash_in[bucket] += contribution
    if bucket == "rorelseresultat" and (transfer := first_match(account, _TRANSFERS)):
      # Off löpande and onto the kind that holds the balance sheet side.
      kind, adjustment = transfer
      adjustments[adjustment] -= contribution
      cash_in[kind] += contribution
    if bucket == "ovrigt" and round_ore(contribution) != 0:
      unclassified.append(account)

  evidence = _balance_evidence(rows, definition) if vouchers is None else _voucher_evidence(vouchers, definition)
  for account, fx in evidence.cash_fx.items():
    bucket = _classify(account, definition)
    if bucket == "rorelseresultat":
      adjustments["orealiserade_kursdifferenser"] -= fx
    else:
      cash_in[bucket] -= fx
  adjustments["ovriga"] = cash_in["justeringar"] + tax.expense_in_operating_profit

  amounts: dict[str, Decimal] = {}

  def section(total: str, lines: Mapping[str, Decimal]) -> None:
    rounded = {key: round_ore(amount) for key, amount in lines.items()}
    amounts.update(rounded)
    amounts[total] = round_ore(sum(rounded.values(), _ZERO))

  section(
    "kassaflode_fore_rorelsekapital",
    {
      "rorelseresultat": cash_in["rorelseresultat"],
      "justeringar_ej_kassaflode": sum(adjustments.values(), _ZERO),
      "erhallen_utdelning": cash_in["erhallen_utdelning"],
      "erhallen_ranta": cash_in["erhallen_ranta"],
      "erlagd_ranta": cash_in["erlagd_ranta"],
      "ovriga_finansiella_poster": cash_in["ovriga_finansiella_poster"],
      "betald_inkomstskatt": tax.paid_income_tax,
      "koncernbidrag": cash_in["koncernbidrag"],
    },
  )
  section(
    "kassaflode_lopande",
    {
      "forandring_varulager": cash_in["varulager"],
      "forandring_rorelsefordringar": cash_in["rorelsefordringar"],
      # Property, pension and yield taxes are working capital: their expense is in rörelseresultat.
      "forandring_rorelseskulder": cash_in["rorelseskulder"] + tax.other_tax_liability_change,
      "ovriga_poster": cash_in["ovrigt"],
    },
  )
  amounts["kassaflode_lopande"] = round_ore(amounts["kassaflode_lopande"] + amounts["kassaflode_fore_rorelsekapital"])

  investing: dict[str, Decimal] = {}
  for kind in KINDS:
    # A sale shows its proceeds, not the cost that left the books.
    net = round_ore(cash_in[kind])
    disposed = max(_ZERO, net + round_ore(evidence.acquisitions.get(kind, _ZERO)))
    investing |= {f"investering_{kind}": net - disposed, f"forsaljning_{kind}": disposed}
  investing |= {
    "forandring_kortfristiga_placeringar": cash_in["kortfristiga_placeringar"],
    "forandring_sparrade_bankmedel": cash_in["sparrade_bankmedel"],
  }
  section("kassaflode_investering", investing)
  borrowed, amortised = _gross_split(cash_in["lan"], evidence.loan_inflow, evidence.loan_outflow)
  section(
    "kassaflode_finansiering",
    {
      "upptagna_lan": borrowed,
      "amortering_lan": amortised,
      "forandring_checkrakningskredit": cash_in["checkrakningskredit"],
      "nyemission": cash_in["nyemission"],
      "erhallna_aktieagartillskott": cash_in["tillskott"],
      "utbetald_utdelning": cash_in["eget_kapital"],
    },
  )

  year_flow = round_ore(sum((amounts[f"kassaflode_{part}"] for part in ("lopande", "investering", "finansiering")), _ZERO))
  opening, closing = _composition(rows, definition, "opening"), _composition(rows, definition, "closing")
  exchange = round_ore(sum(evidence.cash_fx.values(), _ZERO))
  amounts |= {
    "arets_kassaflode": year_flow,
    "likvida_medel_ib": opening["total"],
    "kursdifferens_likvida_medel": exchange,
    "likvida_medel_ub": closing["total"],
  }
  delta_actual, delta_calculated = round_ore(closing["total"] - opening["total"]), round_ore(year_flow + exchange)
  return {
    "period_start": period_start,
    "period_end": period_end,
    "amounts": amounts,
    "justeringar": {key: round_ore(amount) for key, amount in adjustments.items()},
    "likvida_medel": {"definition": definition, "ib": opening, "ub": closing},
    "total_tax_payments": amounts["betald_inkomstskatt"],  # 7.20: never split across categories.
    "unclassified_accounts": sorted(unclassified),
    "reconciliation": reconciliation(delta_actual, delta_calculated),
  }


def reconciliation(delta_actual: Decimal, delta_calculated: Decimal) -> dict[str, Any]:
  mismatch = round_ore(delta_actual - delta_calculated)
  return {"delta_actual": delta_actual, "delta_calculated": delta_calculated, "mismatch_amount": mismatch, "is_reconciled": abs(mismatch) < Decimal("0.01")}
