"""Pure submit-time checks for supplier invoice line items (src/lib/vat/supplier-invoice-line-checks.ts, issue #863)."""

from collections.abc import Mapping, Sequence
from typing import Any

from api.money import round_ore_double
from api.vat.vat_rate_unit import normalize_vat_rate_to_fraction

# Only 25/12/6/0 % are legal Swedish VAT rates (ML 2023:200). The supplier invoice form stores rates as decimal fractions
# (0.25 = 25 %); this list is also the preset dropdown in the form's VAT rate cell.
# Note on the food rate: livsmedel moved from 12 % to 6 % on 1 April 2026 (Prop. 2025/26:55, ML 2023:200), and the
# reduction is currently legislated to revert after 31 December 2027; 6 % then remains legal (books, transport) but stops
# being the food rate. This static allow-list cannot express per-category temporal validity, so revisit at the reversion
# date.
LEGAL_VAT_RATES: tuple[float, ...] = (0.25, 0.12, 0.06, 0)

# Supplier types whose invoices normally carry no Swedish VAT because the buyer self-assesses it (omvänd skattskyldighet,
# ML 6 kap).
_FOREIGN_SUPPLIER_TYPES = ("eu_business", "non_eu_business")

# VAT treatments under which a SUPPLIER invoice carries no Swedish input VAT to deduct (issue #2553).
#
# - `exempt`: the supply is undantagen (ML 10 kap: bank- och försäkringstjänster, hyra, vård, utbildning), so the supplier
#   charges no moms and there is nothing to debit on 2641. The gross is the cost.
# - `export`: an odd label on a purchase, but it carries the same fact: the invoice has no Swedish moms on it (a non-EU
#   seller's invoice, or a purchase whose moms is handled at customs). Nothing was debiterad ingående moms, so nothing goes
#   on 2641 either.
#
# `reverse_charge` is deliberately NOT in this set. It also carries no debiterad moms, but it is routed by the invoice's
# `reverse_charge` boolean into the fiktiv 2614/2645 pair, which is a different posting and already correct; adding it here
# would only duplicate that gate.
_NO_INPUT_VAT_TREATMENTS = frozenset({"exempt", "export"})


def is_legal_vat_rate(rate: Any) -> bool:
  return float(rate) in LEGAL_VAT_RATES


def normalize_vat_rate_to_decimal(rate: Any) -> float:
  """normalizeVatRateToDecimal: a VAT rate that may arrive percent-shaped (25, 12, 6: the AI extraction contract and stale
  staged pending_operations params) as the decimal fraction supplier_invoice_items uses (0.25, 0.12, 0.06; issue #310).
  The result is snapped to the legal Swedish set and anything else (foreign 19/20, non-finite or missing input) maps to 0,
  mirroring the extraction contract: the strict Swedish allowlist applies when converting to a supplier invoice."""
  # roundOre is 2-decimal rounding: exactly the snap a decimal fraction of an integer percent needs.
  decimal = round_ore_double(normalize_vat_rate_to_fraction(rate))
  return decimal if is_legal_vat_rate(decimal) else 0.0


def find_illegal_vat_rate_row(items: Sequence[Mapping[str, Any]]) -> int:
  """findIllegalVatRateRow: the index of the first line whose VAT rate falls outside the legal Swedish set, or -1. Reverse
  charge invoices should skip this check: their line vat_rate is forced to 0 and the self-assessed rate comes from a fixed
  select that only offers legal rates."""
  return next((index for index, item in enumerate(items) if not is_legal_vat_rate(item["vat_rate"])), -1)


def find_reverse_charge_account_warning_rows(items: Sequence[Mapping[str, Any]]) -> list[int]:
  """findReverseChargeAccountWarningRows: the lines that look mis-accounted for a reverse charge invoice: omvänd
  skattskyldighet purchases are normally booked on cost accounts (4xxx/5xxx), so a line on a class 1 (assets) or class 6
  account is worth a second look. Advisory only, never blocking: class 6 has legitimate reverse charge uses (e.g. 6540
  IT-tjänster for EU cloud services). Rows without an account yet are skipped, the separate account-missing check owns
  those."""
  return [index for index, item in enumerate(items) if (item["account_number"] or "").startswith(("1", "6"))]


def is_foreign_supplier_type(supplier_type: str | None) -> bool:
  """isForeignSupplierType: a foreign business, from the EU or outside it: the editor switches omvänd skattskyldighet on
  for one."""
  return supplier_type in _FOREIGN_SUPPLIER_TYPES


def find_unflagged_foreign_zero_vat_rows(items: Sequence[Mapping[str, Any]], reverse_charge: bool, supplier_type: str | None) -> list[int]:
  """findUnflaggedForeignZeroVatRows: the 0 %-VAT lines on a FOREIGN supplier invoice where omvänd skattskyldighet is
  switched off (issue #1042).

  A foreign supplier charging no Swedish VAT is normally a reverse charge purchase: the buyer books both the utgående and
  the ingående moms itself. With the switch off, the registration entry emits neither the 26x4 output leg nor the 44xx/45xx
  basis lines, so ruta 20-24, 30-32 and 48 all stay empty and the momsdeklaration takes the shape Skatteverket rejects (a
  ruta 30 amount with no matching ruta 20 basis). The net moms att betala is usually unchanged for a fully deductible
  purchase, which is exactly why this goes unnoticed.

  Advisory only, never blocking, and deliberately silent for swedish_business: a Swedish 0 % invoice (bankavgift,
  försäkring, hyra) is a genuine exemption that belongs in no box at all. A foreign supplier can also legitimately have
  invoiced 0 % without reverse charge (a non-EU goods purchase cleared at customs, or an EU seller charging its own local
  VAT), which is why the copy asks rather than asserts."""
  if reverse_charge or not is_foreign_supplier_type(supplier_type):
    return []
  return [index for index, item in enumerate(items) if item["vat_rate"] == 0]


def treatment_deducts_input_vat(vat_treatment: str | None) -> bool:
  """treatmentDeductsInputVat: False when the invoice's vat_treatment means no ingående moms may be booked, whatever the
  stored line rates say. The stored rate cannot be trusted on its own: supplier_invoice_items.vat_rate carries a NOT NULL
  DEFAULT 0.25, so a row written before this contract existed can still hold 25 % on an exempt invoice."""
  return vat_treatment not in _NO_INPUT_VAT_TREATMENTS


def default_vat_rate_for_treatment(vat_treatment: str | None) -> float:
  """defaultVatRateForTreatment: the vat_rate a supplier invoice line falls back to when the caller omits it, derived from
  the invoice's vat_treatment instead of a blanket 25 % (issue #2553): an omitted rate on an exempt or export invoice would
  book input VAT the supplier never charged. standard_25 and an unset treatment are 25 %."""
  match vat_treatment:
    case "reduced_12":
      return 0.12
    case "reduced_6":
      return 0.06
    case "reverse_charge" | "export" | "exempt":
      return 0.0
    case _:
      return 0.25
