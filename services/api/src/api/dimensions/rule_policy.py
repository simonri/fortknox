"""The dimension-rule policy table (port of src/lib/bookkeeping/dimension-rule-policy.ts), alone in a dependency-free
module: the request schemas (api.common.api_schemas.journal) derive the v1 voucher doors' accepted source types from
it while they load. api.dimensions.rules and api.dimensions.service re-export both names.

Every journal source type is classified; nothing is exempt by omission (tests/ledger/test_dimension_rules.py pins
the keys to JournalEntrySourceTypeSchema).

ENFORCED: the new business events the policy exists for. A user authors or reviews the lines and can tag them, or the
producer carries the tags of the document it books (manual, bank_transaction, inbox_item, the invoice_* and
supplier_invoice_* registrations and payments, salary_payment, webshop_order, expense_claim, reminder_fee: both legs
of a reminder fee carry the reminded invoice's bag).

EXEMPT: entries that carry no user-supplied tag and replay, derive or settle something already decided. A required
rule could never be satisfied there, and a default/fixed rule would re-tag one side only: opening_balance and import
land history verbatim (BFL 5 kap); year_end, result_appropriation and currency_revaluation are bokslut mechanics;
storno, correction and the credit notes are how history gets fixed (credit notes copy the original's bags); system
(asset disposals, skattekonto), accrual (dissolutions replay the schedule's bag on both lines) and the settlements
(vat_settlement, rot_rut_*, expense_payout, stripe_payout) are computed from balances already booked.
"""

from typing import Literal

type DimensionRulePolicy = Literal["enforced", "exempt"]

DIMENSION_RULE_POLICY: dict[str, DimensionRulePolicy] = {
  "manual": "enforced",
  "bank_transaction": "enforced",
  "inbox_item": "enforced",
  "invoice_created": "enforced",
  "invoice_paid": "enforced",
  "invoice_cash_payment": "enforced",
  "supplier_invoice_registered": "enforced",
  "supplier_invoice_paid": "enforced",
  "supplier_invoice_cash_payment": "enforced",
  "supplier_invoice_privately_paid": "enforced",
  "salary_payment": "enforced",
  "webshop_order": "enforced",
  "expense_claim": "enforced",
  "reminder_fee": "enforced",
  "opening_balance": "exempt",
  "import": "exempt",
  "year_end": "exempt",
  "result_appropriation": "exempt",
  "currency_revaluation": "exempt",
  "storno": "exempt",
  "correction": "exempt",
  "credit_note": "exempt",
  "supplier_credit_note": "exempt",
  "system": "exempt",
  "accrual": "exempt",
  "vat_settlement": "exempt",
  "rot_rut_payout": "exempt",
  "rot_rut_reclaim": "exempt",
  "expense_payout": "exempt",
  "stripe_payout": "exempt",
}
