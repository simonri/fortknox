"""VAT of an utlägg (lib/expenses/expense-claim-vat.ts, purchasing.api.07).

Ported early: the kinds lib/api/schemas.ts reads (platform.delta.03, stubs/platform.csv) and
expenseClaimReverseChargeLines (purchasing.delta.08, the claims service). The receipt's own answer (vatCaseFromReceipt and
the dialog's cases) and the suite are purchasing.api.07's.
"""

from decimal import Decimal
from typing import Any, Literal, get_args

from api.bookkeeping.vat_entries import generate_reverse_charge_purchase_lines
from api.bookkeeping.voucher_line_vat_code import ChartVatRow, reverse_charge_account_conflict, vat_code_rule_for_account
from api.money import to_double

# Omvänd skattskyldighet on an utlägg: a service bought from a seller abroad (ruta 21 or 22).
type ExpenseClaimReverseChargeKind = Literal["eu_services", "non_eu_services"]
EXPENSE_CLAIM_REVERSE_CHARGE_KINDS: tuple[ExpenseClaimReverseChargeKind, ...] = get_args(ExpenseClaimReverseChargeKind.__value__)


def expense_claim_reverse_charge_lines(
  base: Decimal | float, kind: ExpenseClaimReverseChargeKind, expense_account: str, row: ChartVatRow | None
) -> list[dict[str, Any]] | None:
  """The reverse-charge lines of an utlägg on its purchase amount (the receipt carries no VAT, so the amount is the
  beskattningsunderlag), or None when the cost account cannot carry them. An account that reports ruta 20-24 itself keeps
  its box and rate and takes only the fiktiv moms; any other cost account takes it at 25 % with the basis pair of `kind`."""
  if reverse_charge_account_conflict(expense_account, row, kind):
    return None
  rule = vat_code_rule_for_account(expense_account, row)
  if rule["mode"] == "fixed":
    return generate_reverse_charge_purchase_lines(base=to_double(base), rate=rule["code"]["rate"], kind=kind, basis_base=0)
  return generate_reverse_charge_purchase_lines(base=to_double(base), kind=kind)
