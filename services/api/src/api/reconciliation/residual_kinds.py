"""src/lib/reconciliation/residual.ts RESIDUAL_KINDS, in a leaf module: bookkeeping's supplier-payment-lines.ts port reads
it through api.reconciliation.service, which must not import the engine back (residual.py does)."""

RESIDUAL_KINDS: dict[str, dict[str, str]] = {
  # Money that left the bank without a booking: expenses.
  "bank_fee": {"account": "6570", "label_sv": "Bankavgift", "label_en": "Bank fee", "direction": "out"},
  "interest_expense": {"account": "8410", "label_sv": "Räntekostnad", "label_en": "Interest expense", "direction": "out"},
  # Money that reached the bank without a booking: income.
  "interest_income": {"account": "8310", "label_sv": "Ränteintäkt", "label_en": "Interest income", "direction": "in"},
  # Either way, öre-level.
  "rounding": {"account": "3740", "label_sv": "Öresavrundning", "label_en": "Rounding", "direction": "any"},
}
"""Per residual kind of a bank match: its BAS account, Swedish and English label and the direction it applies to."""
