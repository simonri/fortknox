"""Hem's "Fortsätt" list: in-progress work derived purely from draft and mid-lifecycle state (port of src/lib/worklist/resume.ts).

Only draft-state rows are ever read, so a completed flow can never show here. Deliberately not part of the worklist's total: Att göra is
what the system imposes, Fortsätt what the user started and left, and an item shows in exactly one of them."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, Literal, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.worklist.failed_reads import read_rows
from api.bookkeeping.credit_note_state import HAS_ISSUE_STEP_SQL
from api.common.dates import stockholm_year_month, today_iso_stockholm
from api.invoices.quote_status import effective_quote_status, quote_has_live_follow_up

type Row = dict[str, Any]
type ResumeItemKind = Literal["journal_draft", "invoice_draft", "invoice_unsent", "quote_unsent", "quote_to_invoice", "salary_run"]
type ResumeSalaryStatus = Literal["draft", "review", "approved", "paid"]


class ResumeItem(TypedDict):
  kind: ResumeItemKind
  ref: str
  """Stable reference, e.g. 'invoice:<uuid>'."""
  href: str
  context: str | None
  """Free text: verifikat description, customer name, or period."""
  number: NotRequired[str | None]
  amount: NotRequired[Decimal | None]
  currency: NotRequired[str | None]
  salaryStatus: NotRequired[ResumeSalaryStatus]
  late: NotRequired[bool]
  """Work whose own date has passed: an unsent invoice past its invoice date, a stale salary run. Having a number is not a deadline."""
  updated_at: str


RESUME_MAX_ROWS: Final = 3

# A salary run whose period lies this many months back or more is late.
_SALARY_LATE_MONTHS: Final = 2

# How many open and accepted quotes one read scans. Those already invoiced are dropped after the read, so the window is wider than the pane.
RESUME_QUOTE_SCAN: Final = 20

_JOURNAL_DRAFTS: Final = """
  SELECT id, description, updated_at FROM journal_entries
   WHERE company_id = CAST(:c AS uuid) AND status = 'draft'
   ORDER BY updated_at DESC LIMIT :cap
"""

# Fakturor only: quotes, proformas and delivery notes carry a number from insert, so "numbered draft" means "finalized, unsent" only here.
_INVOICE_DRAFTS: Final = f"""
  SELECT id, invoice_number, invoice_date, total, currency, updated_at,
         (SELECT name FROM customers WHERE customers.id = invoices.customer_id AND customers.company_id = CAST(:c AS uuid)) AS customer_name
    FROM invoices
   WHERE company_id = CAST(:c AS uuid) AND document_type = 'invoice' AND status = 'draft' AND {HAS_ISSUE_STEP_SQL}
   ORDER BY updated_at DESC LIMIT :cap
"""

# A draft quote (open or accepted), or a sent one the customer accepted. quote_resume_item decides; the filter only narrows.
_QUOTES: Final = """
  SELECT q.id, q.invoice_number, q.status, q.quote_status, q.valid_until, q.subtotal, q.total, q.currency, q.updated_at,
         (SELECT name FROM customers WHERE customers.id = q.customer_id AND customers.company_id = CAST(:c AS uuid)) AS customer_name,
         (SELECT json_agg(json_build_object('status', i.status, 'subtotal', i.subtotal))
            FROM invoices i WHERE i.converted_from_id = q.id AND i.company_id = CAST(:c AS uuid)) AS conversions,
         (SELECT json_agg(json_build_object('status', o.status))
            FROM sales_orders o WHERE o.source_invoice_id = q.id AND o.company_id = CAST(:c AS uuid)) AS orders
    FROM invoices q
   WHERE q.company_id = CAST(:c AS uuid) AND q.document_type = 'quote'
     AND q.status IN ('draft', 'sent') AND q.quote_status IN ('open', 'accepted')
     AND (q.status = 'draft' OR q.quote_status = 'accepted')
   ORDER BY q.updated_at DESC LIMIT :cap
"""

# The statuses are enumerated on purpose: everything but 'booked' would bring 'corrected' back.
_SALARY_RUNS: Final = """
  SELECT id, period_year, period_month, status, updated_at FROM salary_runs
   WHERE company_id = CAST(:c AS uuid) AND status IN ('draft', 'review', 'approved', 'paid')
   ORDER BY updated_at DESC LIMIT :cap
"""


def is_salary_run_late(period_year: int, period_month: int, now: datetime | None = None) -> bool:
  today = stockholm_year_month(now)
  return (today["year"] - period_year) * 12 + (today["month"] - period_month) >= _SALARY_LATE_MONTHS


def invoice_resume_item(row: Mapping[str, Any], today: str) -> ResumeItem:
  """A draft faktura: still being written, or numbered through Granska & skapa and waiting to be sent. A numbered one is late only once
  its invoice date has passed."""
  unsent = bool(row["invoice_number"])
  late = unsent and bool(row["invoice_date"]) and row["invoice_date"] < today
  return _invoice_item(row, "invoice_unsent" if unsent else "invoice_draft", late=late)


def quote_resume_item(row: Mapping[str, Any], today: str) -> ResumeItem | None:
  """The next step on a quote, or None when there is none:

  - open and never sent: send it;
  - accepted, not fully invoiced and not ordered: create the invoice, whether or not the quote was ever sent, and also after a part
    invoice (crm#1196) until the rest is invoiced;
  - open and sent: the customer decides;
  - expired, declined, cancelled or already invoiced: no work.

  Never late: its dates are the offertdatum and the expiry, and neither is a deadline for the user."""
  if row["status"] == "cancelled":
    return None
  decision = effective_quote_status(dict(row), today)
  if decision == "open" and row["status"] == "draft":
    return _invoice_item(row, "quote_unsent", late=False)
  if decision == "accepted" and not quote_has_live_follow_up(row):
    return _invoice_item(row, "quote_to_invoice", late=False)
  return None


def _invoice_item(row: Mapping[str, Any], kind: ResumeItemKind, *, late: bool) -> ResumeItem:
  return {
    "kind": kind,
    "ref": f"invoice:{row['id']}",
    "href": f"/invoices/{row['id']}",
    "context": row["customer_name"],
    "number": row["invoice_number"],
    "amount": row["total"],
    "currency": row["currency"],
    "late": late,
    "updated_at": row["updated_at"],
  }


def merge_resume_items(items: Sequence[ResumeItem]) -> list[ResumeItem]:
  """Late items first, then the most recently touched, capped."""
  latest_first = sorted(items, key=lambda item: item["updated_at"], reverse=True)
  return sorted(latest_first, key=lambda item: not item.get("late"))[:RESUME_MAX_ROWS]


async def list_resume_items(session: AsyncSession, company_id: UUID | str, now: datetime | None = None) -> list[ResumeItem]:
  """listResumeItems. A read that fails is empty: the worst case is a missing pane, never a broken Hem."""
  now = now or datetime.now(UTC)
  today = today_iso_stockholm(now)

  async def read(sql: str, cap: int = RESUME_MAX_ROWS + 1) -> list[Row]:
    try:
      async with session.begin_nested():
        return await read_rows(session, sql, c=str(company_id), cap=cap)
    except Exception:
      return []

  items: list[ResumeItem] = [
    {
      "kind": "journal_draft",
      "ref": f"journal:{row['id']}",
      "href": f"/bookkeeping/{row['id']}",
      "context": row["description"],
      "updated_at": row["updated_at"],
    }
    for row in await read(_JOURNAL_DRAFTS)
  ]
  items += [invoice_resume_item(row, today) for row in await read(_INVOICE_DRAFTS)]
  items += [item for row in await read(_QUOTES, RESUME_QUOTE_SCAN) if (item := quote_resume_item(row, today))]
  items += [
    {
      "kind": "salary_run",
      "ref": f"salary:{row['id']}",
      "href": f"/salary/runs/{row['id']}",
      "context": f"{row['period_year']}-{row['period_month']:02d}",
      "salaryStatus": row["status"],
      "late": is_salary_run_late(row["period_year"], row["period_month"], now),
      "updated_at": row["updated_at"],
    }
    for row in await read(_SALARY_RUNS)
  ]
  return merge_resume_items(items)
