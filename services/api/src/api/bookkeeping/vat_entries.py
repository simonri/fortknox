"""Reverse-charge VAT lines (port of lib/bookkeeping/vat-entries.ts, in part).

Ported early by bookkeeping.api.01 for the kontantmetoden cut-off the year-end readiness check assesses:
RC_BASIS_ACCOUNTS / isReverseChargeBasisAccount, RC_BASIS_OFFSET_ACCOUNT, resolveReverseChargeRate,
reverseChargeKindForSupplierType and generateReverseChargePurchaseLines with its private basisPairLines,
pickBasisAccount and fiktivMomsLines. The rest of vat-entries.ts stays with bookkeeping.api.09.

Amounts are the TS's doubles (floats) and the lines carry them as the engine's CreateJournalEntryLineInput dicts.
"""

from typing import Any, Literal

from api.common.js_json import js_number
from api.money import js_math_round

type ReverseChargeSupplierType = Literal["eu_business", "non_eu_business", "swedish_business"]
type ReverseChargeKind = Literal["eu_goods", "eu_services", "non_eu_services", "domestic_services"]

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


def reverse_charge_kind_for_supplier_type(supplier_type: ReverseChargeSupplierType) -> ReverseChargeKind:
  if supplier_type == "non_eu_business":
    return "non_eu_services"
  if supplier_type == "swedish_business":
    return "domestic_services"
  return "eu_services"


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
  amount = _round2(base_amount)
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
  vat_amount = js_math_round(base_amount * vat_rate * 100) / 100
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
