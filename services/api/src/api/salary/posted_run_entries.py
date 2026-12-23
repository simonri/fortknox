"""The posted verifikat of a booked (or corrected) salary run, read back from journal_entries (port of
src/lib/salary/posted-run-entries.ts, ported early by salary.api.01). The run page and the bokföringsunderlag PDF
print these, never a recomputed projection: an immutable voucher booked under earlier rules must not be
contradicted by today's."""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.correction_bank_leg import is_bank_ledger_account
from api.money import to_double
from api.salary.rows import attempt, json_rows


class PostedSalaryEntriesReadError(Exception):
  def __init__(self, cause: Any) -> None:
    super().__init__("Kunde inte läsa lönekörningens bokförda verifikat")
    self.name = "PostedSalaryEntriesReadError"
    self.cause = cause


ENTRY_KEYS = (
  ("salaryEntry", "salary_entry_id"),
  ("avgifterEntry", "avgifter_entry_id"),
  ("vacationEntry", "vacation_entry_id"),
  ("pensionEntry", "pension_entry_id"),
)


def posted_net_pay_account(entry: Mapping[str, Any] | None) -> str | None:
  """The bank account a posted salary verifikat credits the net pay on: its credit on a bank account
  (is_bank_ledger_account, the rättelse paths' own definition). None when it credits no bank account. Should a rättelse
  have spread the net pay over several bank accounts, the account carrying the largest credit is the answer."""
  if not entry:
    return None
  credit_by_account: dict[str, float] = {}
  for line in entry["lines"]:
    number = line["account_number"]
    if not is_bank_ledger_account(number, ()):
      continue
    credit = to_double(line["credit_amount"] or 0) - to_double(line["debit_amount"] or 0)
    credit_by_account[number] = credit_by_account.get(number, 0.0) + credit
  account: str | None = None
  largest = 0.0
  for candidate, credit in credit_by_account.items():
    if credit > largest:
      account, largest = candidate, credit
  return account


async def load_posted_salary_run_entries(session: AsyncSession, company_id: Any, run: dict[str, Any]) -> dict[str, dict[str, Any] | None]:
  """The run's posted entries keyed by the run's entry ids. A failed lookup raises PostedSalaryEntriesReadError: it
  must not read as "booked run with no vouchers"."""
  posted = await attempt(
    session,
    """
      SELECT je.id, je.description, je.voucher_series, je.voucher_number,
             coalesce((SELECT jsonb_agg(jsonb_build_object('account_number', l.account_number, 'line_description', l.line_description,
                       'debit_amount', l.debit_amount, 'credit_amount', l.credit_amount) ORDER BY l.sort_order, l.ctid)
                       FROM journal_entry_lines l WHERE l.journal_entry_id = je.id), '[]'::jsonb) AS lines
      FROM journal_entries je
      WHERE je.company_id = :c AND je.source_type = 'salary_payment' AND je.source_id::text = CAST(:r AS text)
    """,
    {"c": company_id, "r": str(run["id"])},
  )
  if posted.error is not None:
    raise PostedSalaryEntriesReadError(posted.error)
  by_id = {str(e["id"]): e for e in json_rows(posted)}

  def to_entry(entry_id: Any) -> dict[str, Any] | None:
    entry = by_id.get(str(entry_id)) if entry_id else None
    if not entry or not entry_id:
      return None
    series = entry.get("voucher_series")
    voucher = f"{series or ''}{'-' if series else ''}{entry['voucher_number']}" if entry.get("voucher_number") is not None else None
    return {
      "description": entry["description"],
      "journal_entry_id": str(entry_id),
      "voucher": voucher,
      "lines": [
        {
          "account_number": li["account_number"],
          "line_description": li["line_description"] if li["line_description"] is not None else "",
          "debit_amount": li["debit_amount"],
          "credit_amount": li["credit_amount"],
        }
        for li in entry["lines"]
      ],
    }

  return {key: to_entry(run.get(column)) for key, column in ENTRY_KEYS}


async def booked_net_pay_account(session: AsyncSession, company_id: Any, run: dict[str, Any]) -> str | None:
  """The bank account a booked run's net pay was credited on: what its payment file pays from. None for a run that is
  not booked yet, which books on the primary bank account, and for a booked run without a salary verifikat (a
  nollkörning). Raises PostedSalaryEntriesReadError like load_posted_salary_run_entries."""
  if run["status"] != "booked" or not run.get("salary_entry_id"):
    return None
  return posted_net_pay_account((await load_posted_salary_run_entries(session, company_id, run))["salaryEntry"])
