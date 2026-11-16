"""The transaction mapping engine (port of lib/bookkeeping/mapping-engine.ts, in part: applySettlementAccount, ported
early by bookkeeping.api.03, whose booking-template tests route a template's bank leg through it; the rule
evaluation, the transfer detection, saveUserMappingRule and the rest stay with bookkeeping.api.06)."""

from api.common.shared_types import MappingResult


def apply_settlement_account(result: MappingResult, bank_account: str) -> MappingResult:
  """Replace any default 1930 references in a mapping result with the actual settlement account, so mapping rules and
  templates that don't explicitly set a bank account work with secondary bank accounts (e.g. 1931)."""
  if bank_account == "1930":
    return result
  return {
    **result,
    "debit_account": bank_account if result["debit_account"] == "1930" else result["debit_account"],
    "credit_account": bank_account if result["credit_account"] == "1930" else result["credit_account"],
  }
