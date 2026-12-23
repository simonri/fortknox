"""Writes suggestion_log rows for decisions on bank lines (port target of src/lib/suggestion-log/record.ts, agent.api.26).

Behaving PortStubs (PLAN 4.10) placed by banking.delta.13 for the ignore door (api.transactions.ignore). Neither step can
fail a booking or an ignore in the TS: a failed snapshot records an empty list, a failed write is logged and dropped. The
stubs answer that failed-snapshot shape and record nothing, so the doors around them work until agent.api.26 lands.
final_from_lines carries its TS body (banking.delta.16's bulk-book door).
"""

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession


async def snapshot_suggestions(session: AsyncSession, company_id: Any, transaction_ids: Sequence[str]) -> dict[str, Any]:
  """snapshotSuggestions: what is on offer for the rows right now, taken before the decision (SuggestionSnapshot with the
  TS keys: companyId, byTransaction, and when the read succeeds entityType, ruleVersion, directBooking)."""
  return {"companyId": company_id, "byTransaction": {}}


async def record_decisions(session: AsyncSession, snapshot: Mapping[str, Any], decisions: Sequence[Mapping[str, Any]], user_id: Any) -> None:
  """recordDecisions: one suggestion_log row per bank line decided (BankLineDecision with the TS keys: transactionId,
  actedOn, final, checks, reviewShown). Never raises."""


def final_from_lines(journal_entry_id: str, lines: Sequence[Mapping[str, Any]], settlement_ledgers: Sequence[str] = ()) -> dict[str, Any]:
  """finalFromLines: what a door that posts explicit lines ({account, debit, credit}) booked. The business account is the
  one account that is neither a cash ledger (19xx), VAT (26xx) nor the row's own settlement ledger
  (businessAccountOfLines); None when the lines carry none or several."""
  accounts = {line["account"] for line in lines if not line["account"].startswith(("19", "26")) and line["account"] not in settlement_ledgers}
  return {
    "journal_entry_id": journal_entry_id,
    "booking": None,
    "account": next(iter(accounts)) if len(accounts) == 1 else None,
    "vat_treatment": None,
    "lines": list(lines),
  }
