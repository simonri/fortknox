"""VAT of an utlägg (lib/expenses/expense-claim-vat.ts, purchasing.api.07).

Typed stub: only what lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv).
"""

from typing import Literal, get_args

# Omvänd skattskyldighet on an utlägg: a service bought from a seller abroad (ruta 21 or 22).
type ExpenseClaimReverseChargeKind = Literal["eu_services", "non_eu_services"]
EXPENSE_CLAIM_REVERSE_CHARGE_KINDS: tuple[ExpenseClaimReverseChargeKind, ...] = get_args(ExpenseClaimReverseChargeKind.__value__)
