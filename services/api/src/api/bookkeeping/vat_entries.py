"""Reverse-charge VAT lines (port of lib/bookkeeping/vat-entries.ts).

Ported early by bookkeeping.api.01 for the kontantmetoden cut-off the year-end readiness check assesses:
RC_BASIS_ACCOUNTS / isReverseChargeBasisAccount, RC_BASIS_OFFSET_ACCOUNT, resolveReverseChargeRate,
reverseChargeKindForSupplierType and generateReverseChargePurchaseLines with its private basisPairLines,
pickBasisAccount and fiktivMomsLines. Ported early by bookkeeping.api.03 for the booking templates: getVatRate,
costAccountReportsRcBasis and generateInputVatLine. Ported early by bookkeeping.api.07 for the proposal lines:
GENERATED_VAT_ACCOUNTS / isGeneratedVatAccount and isReverseChargeBasisLeg. Ported early by bookkeeping.api.08
for the supplier credit note and buildDomesticExpenseLines: generateReverseChargeBasisLines, extractNetAmount and
extractVatAmount. bookkeeping.api.09 completes the file: REVERSE_CHARGE_KINDS, REVERSE_CHARGE_TREATMENT_KINDS,
isReverseChargeKind and reverseChargeKindRuta. bookkeeping.delta.18 ports bankRowVatLines early, with the fiktiv moms on
netVat and getVatRate's two treatments of the f55bc8614 pin, for the category and template builders. bookkeeping.delta.19
ports isImportBasisAccount, reverseChargeKindForBasisAccount, costAccountRcBasisRate, reverseChargeOnAccount,
reverseChargePurchasesOn, outputVatTreatmentOfAccount and vatAccountNature early for the counterparty templates;
bookkeeping.delta.21 chartVatTreatmentsOf for the chart the mapping engine settles a reverse charge with. The
rest of the file reaches that pin with bookkeeping.delta.23.

Amounts are the TS's doubles (floats) and the lines carry them as the engine's CreateJournalEntryLineInput dicts.
"""

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.bookkeeping.gross_split import gross_vat, net_vat
from api.bookkeeping.vat_registration import is_rate_bearing
from api.common.js_error import UNDEFINED
from api.common.js_json import js_number, js_to_number
from api.common.shared_types import VatJournalLine
from api.money import from_double, js_math_round, round_ore_double
from api.reports.vat_filing_gate import rc_basis_account_rate
from api.vat import moms_box_mapping
from api.vat import service as vat


def get_vat_rate(treatment: Any) -> float:
  """The rate of a VAT treatment: 0.25 / 0.12 / 0.06, 0 for reverse charge (domestic included), export, exempt and
  outside_scope, and 0.25 for anything else (the TS's default arm)."""
  if treatment == "standard_25":
    return 0.25
  if treatment == "reduced_12":
    return 0.12
  if treatment == "reduced_6":
    return 0.06
  if treatment in ("reverse_charge", "reverse_charge_domestic", "export", "exempt", "outside_scope"):
    return 0.0
  return 0.25


type ReverseChargeSupplierType = Literal["eu_business", "non_eu_business", "swedish_business"]
type ReverseChargeKind = Literal["eu_goods", "eu_services", "non_eu_services", "domestic_services"]

# Fiktiv-moms VAT accounts: self-assessed output VAT for reverse charge (2614/2624/2634) and import (2615/2625/2635),
# plus the offsetting calculated input legs (2645 EU/non-EU, 2647 domestic RC). The transaction total IS the tax base,
# so the amount booked here is total * rate added on top, never rate/(1+rate) extracted. Ported early by
# bookkeeping.api.04 for the counterparty templates.
REVERSE_CHARGE_VAT_ACCOUNTS: frozenset[str] = frozenset({"2614", "2624", "2634", "2615", "2625", "2635", "2645", "2647"})


def is_reverse_charge_vat_account(account: str) -> bool:
  return account in REVERSE_CHARGE_VAT_ACCOUNTS


# Every moms account a generated verifikat can carry: the domestic output legs, the fiktiv-moms and import legs, the
# deductible input leg 2641 and the clearing account 2650. Tells a proposal's moms lines apart from its business line
# (ported early by bookkeeping.api.07 for proposal-lines.ts).
GENERATED_VAT_ACCOUNTS: frozenset[str] = frozenset(
  {
    "2610",
    "2611",
    "2612",
    "2613",
    "2616",
    "2617",
    "2618",
    "2620",
    "2621",
    "2622",
    "2623",
    "2630",
    "2631",
    "2632",
    "2633",
    "2641",
    "2642",
    "2650",
    *REVERSE_CHARGE_VAT_ACCOUNTS,
  }
)


def is_generated_vat_account(account: str) -> bool:
  """True for a moms leg of a generated verifikat (ingående, utgående, fiktiv or clearing)."""
  return account in GENERATED_VAT_ACCOUNTS


# The reverse-charge kind a purchase books when nothing says which: EU services, the most common reverse-charge
# purchase (ported early by bookkeeping.api.04).
DEFAULT_REVERSE_CHARGE_KIND: "ReverseChargeKind" = "eu_services"

# Expense/basis accounts that already populate momsdeklaration ruta 20-24 directly when debited.
RC_BASIS_ACCOUNTS: frozenset[str] = frozenset(
  {
    "4515",
    "4516",
    "4517",
    "4535",
    "4536",
    "4537",
    "4531",
    "4532",
    "4533",
    "4415",
    "4416",
    "4417",
    "4425",
    "4426",
    "4427",
  }
)

# The offsetting credit of the basis pair (45xx debited for the statistic, 4598 credited).
RC_BASIS_OFFSET_ACCOUNT = "4598"


def is_reverse_charge_basis_account(account: str) -> bool:
  return account in RC_BASIS_ACCOUNTS


def is_reverse_charge_basis_leg(account: str) -> bool:
  """Either leg of the basis pair: a 44xx/45xx basis account or the 4598 offset (ported early by bookkeeping.api.07)."""
  return is_reverse_charge_basis_account(account) or account == RC_BASIS_OFFSET_ACCOUNT


# The momsdeklaration boxes a reverse-charge purchase's basbelopp lands in.
_RC_BASIS_BOXES = frozenset({"ruta20", "ruta21", "ruta22", "ruta23", "ruta24"})
_RC_BASIS_RANGE = re.compile(r"4[45][0-9]{2}")


def cost_account_reports_rc_basis(account: str, account_vat_treatment: Any = UNDEFINED) -> bool:
  """Whether debiting `account` already reports the reverse-charge basbelopp (ruta 20-24), so the parallel 45xx/4598
  basis pair must not be added. A row's configured treatment decides (an unconfigured account reports only when it
  is one of the static RC_BASIS_ACCOUNTS); without the row (UNDEFINED, the pure producers: mapping rules, booking
  templates) the 44xx/45xx range stands in. `/^4[45]\\d{2}$/` is matched as JS does: ASCII digits, no trailing
  newline."""
  if account_vat_treatment is UNDEFINED:
    return _RC_BASIS_RANGE.fullmatch(account) is not None
  if vat.is_account_vat_treatment(account_vat_treatment):
    from api.common.js_json import js_to_number

    mapping = vat.resolve_vat_treatment_ruta(account_vat_treatment, js_to_number(account[:1]), account)  # type: ignore[arg-type]
    return mapping is not None and mapping.get("box") in _RC_BASIS_BOXES
  return is_reverse_charge_basis_account(account)


def resolve_reverse_charge_rate(item: dict[str, Any]) -> float:
  """The self-assessed rate of a reverse-charge line: an explicit reverse_charge_rate, else a positive vat_rate, else
  the 25 % huvudregel."""
  explicit = item.get("reverse_charge_rate")
  if explicit is not None and explicit > 0:
    return explicit
  vat_rate = item.get("vat_rate")
  if vat_rate is not None and vat_rate > 0:
    return vat_rate
  return 0.25


# Every reverse-charge kind, in the TS's order.
REVERSE_CHARGE_KINDS: tuple["ReverseChargeKind", ...] = ("eu_goods", "eu_services", "non_eu_services", "domestic_services")

# vat_treatment spellings that name the basis box of a reverse-charge purchase (chart_of_accounts
# default_vat_treatment's vocabulary). A booking surface that accepts one books vat_treatment 'reverse_charge' with this
# kind; plain 'reverse_charge' keeps working and takes DEFAULT_REVERSE_CHARGE_KIND.
REVERSE_CHARGE_TREATMENT_KINDS: dict[str, "ReverseChargeKind"] = {
  "reverse_charge_eu_goods": "eu_goods",
  "reverse_charge_eu_services": "eu_services",
  "reverse_charge_non_eu_services": "non_eu_services",
}


def is_reverse_charge_kind(value: Any) -> bool:
  """`typeof value === 'string' && REVERSE_CHARGE_KINDS.includes(value)`."""
  return isinstance(value, str) and value in REVERSE_CHARGE_KINDS


def reverse_charge_kind_ruta(kind: ReverseChargeKind) -> Literal["ruta20", "ruta21", "ruta22", "ruta24"]:
  """The momsdeklaration box the basis pair of a kind lands in (eu_services, and anything else, ruta21)."""
  if kind == "eu_goods":
    return "ruta20"
  if kind == "non_eu_services":
    return "ruta22"
  if kind == "domestic_services":
    return "ruta24"
  return "ruta21"


def reverse_charge_kind_for_supplier_type(supplier_type: ReverseChargeSupplierType) -> ReverseChargeKind:
  if supplier_type == "non_eu_business":
    return "non_eu_services"
  if supplier_type == "swedish_business":
    return "domestic_services"
  return "eu_services"


def supplier_invoice_reverse_charge_kind(supplier_type: ReverseChargeSupplierType, invoice_kind: str | None) -> ReverseChargeKind:
  """supplierInvoiceReverseChargeKind (ported early by bookkeeping.delta.18 for booking_mode): the kind a supplier
  invoice's reverse charge books. An EU supplier's invoice says goods (ruta 20) in reverse_charge_kind (crm#1323);
  None, and every other supplier type, books what the type books."""
  if supplier_type == "eu_business" and invoice_kind == "eu_goods":
    return "eu_goods"
  return reverse_charge_kind_for_supplier_type(supplier_type)


# The import basis accounts (4545-4547, ruta 50), derived from VAT_ACCOUNT_TABLE.
_IMPORT_BASIS_ACCOUNTS: frozenset[str] = frozenset(moms_box_mapping.import_basis_accounts())


def is_import_basis_account(account: str) -> bool:
  """isImportBasisAccount: an import basis account (4545-4547), import VAT in ruta 50, not a reverse-charge basis."""
  return account in _IMPORT_BASIS_ACCOUNTS


def reverse_charge_kind_for_basis_account(account: str) -> dict[str, Any] | None:
  """reverseChargeKindForBasisAccount: the {kind, rate} a basis account stands for (4531 is non-EU services at 25 %);
  None for any other account, and for domestic goods (4415-4417), which have no kind."""
  for kind in REVERSE_CHARGE_KINDS:
    for rate in (0.25, 0.12, 0.06):
      picked = _pick_basis_account(rate, kind)
      if picked is not None and picked[0] == account:
        return {"kind": kind, "rate": rate}
  return None


# The momssatser the declaration buckets a reverse-charge basis at (ruta 30, 31, 32).
_RC_BASIS_RATES = (0.25, 0.12, 0.06)


def cost_account_rc_basis_rate(account: str, code: dict[str, Any] | None) -> float | None:
  """costAccountRcBasisRate: the momssats at which a debit on `account` reports a reverse-charge purchase's basis in
  ruta 20-24 by itself, or None when it reports none (a producer books the basis pair beside it). A configured momskod
  decides; an unconfigured account reports only when it is a static BAS basis account, at that account's sats. `code`
  is the account's entry in the company's ChartVatTreatments (None when it has none)."""
  treatment = code.get("default_vat_treatment") if code else None
  # isAccountVatTreatment(null) is false: only a configured treatment is asked.
  if treatment is not None and vat.is_account_vat_treatment(treatment):
    account_class = js_to_number(account[:1])
    mapping = vat.resolve_vat_treatment_ruta(treatment, account_class, account)  # type: ignore[arg-type]
    if not mapping or mapping.get("box") not in _RC_BASIS_BOXES:
      return None
    rate = code.get("default_vat_rate") if code else None
    if rate is None:
      rate = vat.default_rate_for_vat_treatment(treatment, account_class)
    return rate if rate is not None and rate in _RC_BASIS_RATES else None
  return rc_basis_account_rate(account)


def reverse_charge_on_account(account: str, purchase_rate: float, chart: Mapping[str, dict[str, Any]]) -> dict[str, Any]:
  """reverseChargeOnAccount: {rate, basisPair} of a reverse-charge purchase booked on `account`: on an account that
  reports ruta 20-24 itself at that account's momssats and without a basis pair, otherwise at the purchase's own rate
  with the pair."""
  own = cost_account_rc_basis_rate(account, chart.get(account))
  return {"rate": purchase_rate, "basisPair": True} if own is None else {"rate": own, "basisPair": False}


def reverse_charge_purchases_on(
  purchase: Mapping[str, Any], cost_lines: Sequence[Mapping[str, Any]], chart: Mapping[str, dict[str, Any]]
) -> list[dict[str, Any]]:
  """reverseChargePurchasesOn: a reverse-charge purchase ({base, rate, kind}) settled against the cost lines
  ({account, amount}) it is booked on (crm#1096), as the purchases generate_reverse_charge_purchase_lines books
  ({base, rate, kind, basis_base}). A line on an account that reports ruta 20-24 itself takes its share out of the
  basis pair and is self-assessed at that account's momssats; the rest stays at the purchase's rate with the pair."""
  reported = 0.0
  re_rated: dict[float, float] = {}
  for line in cost_lines:
    assessed = reverse_charge_on_account(line["account"], purchase["rate"], chart)
    if assessed["basisPair"]:
      continue
    reported = round_ore_double(reported + line["amount"])
    rate = assessed["rate"]
    if rate != purchase["rate"]:
      re_rated[rate] = round_ore_double(re_rated.get(rate, 0) + line["amount"])
  re_rated_base = round_ore_double(sum(re_rated.values(), 0.0))
  own_rate_base = purchase["base"] if re_rated_base == 0 else max(0, round_ore_double(purchase["base"] - re_rated_base))
  purchases: list[dict[str, Any]] = []
  if own_rate_base > 0:
    purchases.append({**purchase, "base": own_rate_base, "basis_base": max(0, round_ore_double(purchase["base"] - reported))})
  for rate, base in re_rated.items():
    if base > 0:
      purchases.append({"base": base, "rate": rate, "kind": purchase["kind"], "basis_base": 0})
  return purchases


def _round2(value: float) -> float:
  """`Math.round(x * 100) / 100` in doubles."""
  return js_math_round(value * 100) / 100


def _pick_basis_account(vat_rate: float, kind: ReverseChargeKind) -> tuple[str, str] | None:
  rate_idx = 0 if vat_rate == 0.25 else 1 if vat_rate == 0.12 else 2 if vat_rate == 0.06 else -1
  if rate_idx < 0:
    return None
  if kind == "eu_goods":
    return (["4515", "4516", "4517"][rate_idx], "Inköp varor från annat EU-land")
  if kind == "eu_services":
    return (["4535", "4536", "4537"][rate_idx], "Inköp tjänster annat EU-land")
  if kind == "non_eu_services":
    return (["4531", "4532", "4533"][rate_idx], "Inköp tjänster land utanför EU")
  return (["4425", "4426", "4427"][rate_idx], "Inköp tjänster i Sverige omvänd skattskyldighet")


def _basis_pair_lines(base_amount: float, vat_rate: float, kind: ReverseChargeKind) -> list[dict[str, Any]]:
  if base_amount <= 0:
    return []
  basis = _pick_basis_account(vat_rate, kind)
  if basis is None:
    return []
  account, label = basis
  amount = round_ore_double(base_amount)
  rate_label = f"{js_number(js_math_round(vat_rate * 100))}%"
  return [
    {
      "account_number": account,
      "debit_amount": amount,
      "credit_amount": 0,
      "line_description": f"{label} {rate_label} (basbelopp omvänd skattskyldighet)",
    },
    {
      "account_number": RC_BASIS_OFFSET_ACCOUNT,
      "debit_amount": 0,
      "credit_amount": amount,
      "line_description": f"Motkonto beräknad omvänd moms {rate_label}",
    },
  ]


def _fiktiv_moms_lines(base_amount: float, vat_rate: float, is_domestic: bool) -> list[dict[str, Any]]:
  vat_amount = net_vat(base_amount, vat_rate)
  output_account = {0.25: "2614", 0.12: "2624", 0.06: "2634"}.get(vat_rate, "2614")
  input_account = "2647" if is_domestic else "2645"
  context = "omvänd skattskyldighet i Sverige" if is_domestic else "omvänd skattskyldighet"
  pct = js_number(vat_rate * 100)
  return [
    {
      "account_number": input_account,
      "debit_amount": vat_amount,
      "credit_amount": 0,
      "line_description": f"Fiktiv ingående moms {pct}% ({context})",
    },
    {
      "account_number": output_account,
      "debit_amount": 0,
      "credit_amount": vat_amount,
      "line_description": f"Fiktiv utgående moms {pct}% ({context})",
    },
  ]


def generate_reverse_charge_purchase_lines(
  *, base: float, kind: ReverseChargeKind, rate: float | None = None, basis_base: float | None = None
) -> list[dict[str, Any]]:
  """The complete line set of a reverse-charge purchase: the fiktiv-moms pair (2645|2647 D / 26x4 K) and the basis
  pair (44xx|45xx D / 4598 K). `basis_base` is the part of `base` that still needs the basis pair (default: all)."""
  if not (base > 0):
    return []
  rate_ = 0.25 if rate is None else rate
  return [
    *_fiktiv_moms_lines(base, rate_, kind == "domestic_services"),
    *_basis_pair_lines(base if basis_base is None else basis_base, rate_, kind),
  ]


type BankRowNature = Literal["expense", "income"]
"""What a bank row's business line is: a purchase or a sale."""


def output_vat_treatment_of_account(account: str) -> Literal["standard_25", "reduced_12", "reduced_6"] | None:
  """outputVatTreatmentOfAccount: the treatment of an utgående moms account (2611 is 25 %, 2621 12 %, 2631 6 %, and
  their siblings), read off bookingVatRole; None for any other account, reverse-charge legs included."""
  role = moms_box_mapping.booking_vat_role(account)
  return role if role in ("standard_25", "reduced_12", "reduced_6") else None  # type: ignore[return-value]


def vat_account_nature(account: str | None) -> BankRowNature | None:
  """vatAccountNature: which kind of booking a moms account belongs to: utgående moms is a sale's, ingående moms (264x)
  and the reverse-charge legs a purchase's. None for no account or any other account."""
  if not account:
    return None
  if output_vat_treatment_of_account(account):
    return "income"
  role = moms_box_mapping.booking_vat_role(account)
  return "expense" if role in ("input", "reverse_charge") else None


def bank_row_vat_lines(
  *,
  treatment: str | None,
  abs_sek: float,
  nature: BankRowNature,
  reversal: bool,
  vat_amount: float | None = None,
  reverse_charge_kind: ReverseChargeKind | None = None,
) -> list[VatJournalLine]:
  """bankRowVatLines: the moms lines of a bank row booked by a category or a catalog template, so the same row books the
  same moms whichever of the two decided it:

                       purchase        refund of it      sale     refund of it
     25, 12, 6 %       D 2641          K 2641            K 26x1   D 26x1
     reverse charge    the whole set   the set reversed  none     none
     any other, none   none            none              none     none

  Rate-based moms sits inside the gross. A reversal takes it back on the account it was booked on
  (swedish-daily-bookkeeping, payment-providers.md §10; swedish-invoice-compliance, invoice-rules.md §5). Reverse charge
  is the buyer's self-assessment, so the whole set (generate_reverse_charge_purchase_lines) is added on top and a sale
  carries no Swedish moms in either direction.

  `abs_sek` is the row's gross in SEK. `nature` is what the booking is, which the row's sign alone does not say;
  `reversal` is money running against it. `treatment` is the one the booking resolved (vat_treatment_for_registration
  has already run). `vat_amount` is the underlag's moms in SEK, in place of the rate's. `reverse_charge_kind` picks the
  basis box of a reverse-charge purchase."""
  if treatment == "reverse_charge":
    if nature == "income":
      return []
    return [
      _vat_journal_line(
        line["account_number"],
        line["credit_amount"] if reversal else line["debit_amount"],
        line["debit_amount"] if reversal else line["credit_amount"],
        line.get("line_description") or "",
      )
      for line in generate_reverse_charge_purchase_lines(base=abs_sek, kind=reverse_charge_kind or DEFAULT_REVERSE_CHARGE_KIND)
    ]
  if not is_rate_bearing(treatment):
    return []

  from api.bookkeeping.service import get_output_vat_account

  rate = get_vat_rate(treatment)
  amount = gross_vat(abs_sek, rate) if vat_amount is None else vat_amount
  if not amount > 0:
    return []
  purchase = nature == "expense"
  on_debit = purchase != reversal
  label = "Ingående moms" if purchase else "Utgående moms"
  if reversal:
    label = f"Återföring {label.lower()}"
  account = resolve_account_role(PINNED_JURISDICTION, "input_vat") if purchase else get_output_vat_account(str(treatment))
  description = f"{label} {js_number(rate * 100)}%" if vat_amount is None else f"{label} (enligt underlag)"
  return [_vat_journal_line(account, amount if on_debit else 0, 0 if on_debit else amount, description)]


def _vat_journal_line(account_number: str, debit: float, credit: float, description: str) -> VatJournalLine:
  return {"account_number": account_number, "debit_amount": from_double(float(debit)), "credit_amount": from_double(float(credit)), "description": description}


def generate_reverse_charge_basis_lines(base_amount: float, vat_rate: float | None, supplier_type: ReverseChargeSupplierType) -> list[dict[str, Any]]:
  """generateReverseChargeBasisLines (ported early by bookkeeping.api.08 for the supplier credit note): only the
  basis pair (44xx|45xx D / 4598 K) of a reverse-charge purchase, for the supplier type's kind. None is the TS
  `vatRate = 0.25` default (an `undefined` passed in the middle of the arguments)."""
  rate = 0.25 if vat_rate is None else vat_rate
  return _basis_pair_lines(base_amount, rate, reverse_charge_kind_for_supplier_type(supplier_type))


def generate_input_vat_line(total_amount: float, vat_rate: float = 0.25) -> dict[str, Any] | None:
  """The input VAT deduction line of a domestic purchase (D 2641 Debiterad ingående moms): the VAT inside a
  VAT-inclusive total, `Math.round(total * rate / (1 + rate) * 100) / 100`. None at rate 0."""
  if vat_rate == 0:
    return None
  vat_amount = js_math_round((total_amount * vat_rate) / (1 + vat_rate) * 100) / 100
  return {
    "account_number": "2641",
    "debit_amount": vat_amount,
    "credit_amount": 0,
    "line_description": f"Ingående moms {js_number(vat_rate * 100)}%",
  }


def generate_sales_vat_lines(*, vat_treatment: Any, base_amount: float, direction: str = "sales") -> list[dict[str, Any]]:
  """generateSalesVatLines (ported early by bookkeeping.api.06 for the invoice line builders): the output VAT line of a
  sale, Cr 2611/2621/2631 for `base * rate` rounded to the öre; no line at rate 0 or for a treatment without an output
  account. `direction` is carried as the TS config carried it and not read."""
  vat_rate = get_vat_rate(vat_treatment)
  if vat_rate == 0:
    return []
  vat_amount = js_math_round(float(base_amount) * vat_rate * 100) / 100
  account = {"standard_25": "2611", "reduced_12": "2621", "reduced_6": "2631"}.get(vat_treatment)
  if account is None:
    return []
  return [
    {
      "account_number": account,
      "debit_amount": 0,
      "credit_amount": vat_amount,
      "line_description": f"Utgående moms {js_number(vat_rate * 100)}%",
    }
  ]


def extract_net_amount(total_amount: float, vat_rate: float) -> float:
  """extractNetAmount (ported early by bookkeeping.api.08 for buildDomesticExpenseLines): the net of a VAT-inclusive
  total, `Math.round(total / (1 + rate) * 100) / 100`; the total itself at rate 0."""
  if vat_rate == 0:
    return total_amount
  return js_math_round((total_amount / (1 + vat_rate)) * 100) / 100


def extract_vat_amount(total_amount: float, vat_rate: float) -> float:
  """extractVatAmount (ported early by bookkeeping.api.08): the VAT inside a VAT-inclusive total,
  `Math.round((total - total / (1 + rate)) * 100) / 100`; 0 at rate 0."""
  if vat_rate == 0:
    return 0
  return js_math_round((total_amount - total_amount / (1 + vat_rate)) * 100) / 100


def chart_vat_treatments_of(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
  """src/lib/bookkeeping/vat-entries.ts chartVatTreatmentsOf: the company's momskoder by account number (a
  ChartVatTreatments), from chart rows {account_number, default_vat_treatment, default_vat_rate} (a numeric rate may
  arrive as a string)."""
  chart: dict[str, dict[str, Any]] = {}
  for row in rows:
    raw = row.get("default_vat_rate")
    rate = None if raw is None else float(js_to_number(raw)) if isinstance(raw, str) else float(raw)
    chart[row["account_number"]] = {
      "default_vat_treatment": row.get("default_vat_treatment"),
      "default_vat_rate": rate if rate is not None and math.isfinite(rate) else None,
    }
  return chart
