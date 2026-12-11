"""The bank side's answers to the decision log's "what did you offer on these bank lines, under which rules, and how does
your policy band each offer?" (port of src/lib/composition/bank-line-suggestions.ts; contract
api.agent.suggestion_log.bank_line_suggestions). Each member calls a function the transactions block already had, or
reads its constant, unchanged and at the moment the log reads it."""

from api.agent.suggestion_log.bank_line_suggestions import BankLineSuggestions
from api.transactions import direct_booking, propose

BANK_LINE_SUGGESTIONS = BankLineSuggestions(
  module="transactions",
  rules_revision=lambda company_id: propose.bank_proposal_rules_revision(company_id),
  policy_version=lambda: direct_booking.DIRECT_BOOKING_POLICY_VERSION,
  propose=lambda *args, **kwargs: propose.propose_for_transactions(*args, **kwargs),
  confidence_band=lambda proposal, booking: direct_booking.confidence_band(proposal, booking),
)
