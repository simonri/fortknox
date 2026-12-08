"""The inbox's answer to the reports' "what does each verifikat without underlag need next?" (port of
src/lib/composition/missing-underlag-errands.ts; contract api.reports.missing_underlag_errands). The rows to classify are
capped at the receipt hunt's own window."""

from api.expenses.receipt_hunt import agent_worklist
from api.reports.missing_underlag_errands import MissingUnderlagErrands

MISSING_UNDERLAG_ERRANDS = MissingUnderlagErrands(
  module="inbox",
  max_rows=agent_worklist.VERIFIKAT_WINDOW,
  kinds=lambda *args, **kwargs: agent_worklist.verifikat_next_step_kinds(*args, **kwargs),
)
