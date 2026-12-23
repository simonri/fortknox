"""The business events of the periodiseringar, for the posting port (port of
src/lib/bookkeeping/accruals/business-events.ts): an accrual schedule's dissolution (ledger.accrual), the stornos the
schedule service makes of them (ledger.storno), and a periodisering the year-end wizard books at balansdagen
(ledger.accrual, or payroll.vacation_liability_adjusted for the semesterlöneskuld). Pure: built only while POSTING_EVENTS
is shadow or strict, never while it is off.

A schedule spreads one line of an invoice over the months of its service period, and a schedule has no typed handle of its
own, so a dissolution's subject is that invoice (a supplier invoice, or a customer invoice for a förutbetald intäkt); the
verifikat's source_id names the schedule. A year-end periodisering's subject is the fiscal period it closes. No party and
no category: the invoice carries the counterparty, and an account is never read as a category. Amounts are SEK magnitudes.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.bookkeeping import posting_port


def _subject_of(schedule: Mapping[str, Any]) -> dict[str, str] | None:
  if schedule.get("source_kind") == "manual":
    origin = schedule.get("origin_journal_entry_id")
    return {"type": "journal_entry", "id": str(origin)} if origin else {"type": "accrual_schedule", "id": str(schedule["id"])}
  if schedule.get("supplier_invoice_id"):
    return {"type": "supplier_invoice", "id": str(schedule["supplier_invoice_id"])}
  if schedule.get("invoice_id"):
    return {"type": "invoice", "id": str(schedule["invoice_id"])}
  return None


def accrual_dissolution_business_event(*, schedule: Mapping[str, Any], occurred_on: str, amount: Decimal, link_basis: dict[str, Any]) -> dict[str, Any]:
  """accrualDissolutionBusinessEvent (kind ledger.accrual): one month's share, dated the month it belongs to even when the
  verifikat moved to a later date (a posting floor, a lock date or a closed year), or the rest of the schedule dissolved
  at once, dated the day it was dissolved."""
  return {
    "kind": "ledger.accrual",
    "category": None,
    "occurredOn": occurred_on,
    "subject": _subject_of(schedule),
    "currency": "SEK",
    "amount": abs(amount),
    "amountSek": abs(amount),
    **posting_port.posting_evidence(link_basis),
    "mappingVersion": posting_port.mapping_version("accrualSchedule"),
    "jurisdiction": "SE",
  }


def accrual_storno_business_event(*, schedule: Mapping[str, Any], occurred_on: str, link_basis: dict[str, Any]) -> dict[str, Any]:
  """accrualStornoBusinessEvent (kind ledger.storno, linked with role reversal), dated the day it is made: the invoice
  credited (user_created), or a month a concurrent run had already posted (system_derived). No amount and no rule version:
  a storno mirrors its original's lines."""
  return {
    "kind": "ledger.storno",
    "category": None,
    "occurredOn": occurred_on,
    "subject": _subject_of(schedule),
    **posting_port.posting_evidence(link_basis),
    "jurisdiction": "SE",
  }


def year_end_accrual_business_event(*, accrual: str, fiscal_period_id: str, period_end: str, amount: Decimal, link_basis: dict[str, Any]) -> dict[str, Any]:
  """yearEndAccrualBusinessEvent: a periodisering the year-end wizard books at balansdagen (source type manual):
  ledger.accrual, except the semesterlöneskuld's adjustment, which is payroll.vacation_liability_adjusted under
  expense.personnel as the semesterårsavslut records it. Subject the fiscal period closed, dated its last day; the amount
  is the proposal's."""
  vacation = accrual == "vacation_liability_change"
  return {
    "kind": "payroll.vacation_liability_adjusted" if vacation else "ledger.accrual",
    "category": "expense.personnel" if vacation else None,
    "occurredOn": period_end,
    "subject": {"type": "fiscal_period", "id": fiscal_period_id},
    "currency": "SEK",
    "amount": abs(amount),
    "amountSek": abs(amount),
    **posting_port.posting_evidence(link_basis),
    "mappingVersion": posting_port.mapping_version("yearEndAccruals"),
    "jurisdiction": "SE",
  }
