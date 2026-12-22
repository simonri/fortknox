"""Port of the `get_account_gl_lines_for_matching(p_company_id, p_account_number, p_date_from, p_date_to,
p_include_matched)` RPC (db_objects: reconciliation, python_service), from its body at f55bc8614
(20261023094100): bank_account_candidate_lines over bank_account_candidate_entries' verifikat
(api.reconciliation.candidates), which carry the rules and the tenant guard.

Posted lines on the account as bank-match candidates, each with how many bank transactions already settle the voucher
ON THIS ACCOUNT (linked_transaction_count) and, for a voucher that 1:N slices settle in part, what they leave of it
(remaining_amount).
"""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.reconciliation.candidates import bank_account_candidate_entries, bank_account_candidate_lines


def _as_date(value: date | str | None) -> date | None:
  """`p_date_from: dateFrom || null`: an empty string is no bound; an ISO string is the date it names."""
  if not value:
    return None
  return value if isinstance(value, date) else date.fromisoformat(value)


async def get_account_gl_lines_for_matching(
  session: AsyncSession,
  company_id: UUID | str,
  account_number: str = "1930",
  date_from: date | str | None = None,
  date_to: date | str | None = None,
  *,
  include_matched: bool = False,
) -> list[dict[str, Any]]:
  """The RPC's rows as dicts (line_id, journal_entry_id, debit_amount, credit_amount, line_description, entry_date,
  voucher_number, voucher_series, entry_description, source_type, linked_transaction_count, remaining_amount), in
  entry_date, voucher_number order."""
  from_, to = _as_date(date_from), _as_date(date_to)
  entry_ids = await bank_account_candidate_entries(session, company_id, account_number, from_, to, include_matched)
  return await bank_account_candidate_lines(session, company_id, account_number, from_, to, include_matched, entry_ids)
