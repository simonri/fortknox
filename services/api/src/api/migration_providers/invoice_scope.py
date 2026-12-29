"""Which provider invoices a migration run pays the detail-fetch cost for (port of
src/extensions/general/arcim-migration/lib/invoice-scope.ts).

The provider lists the company's whole invoice register, every year since the account was opened. The ledger exists here
only for the fiscal years the SIE import brought over, so a paid invoice outside them has no verifikat to link to and no
balance to carry (#2469). Kept:
- an unpaid invoice issued up to the scope's last day, from any year: an open receivable or payable;
- a paid invoice issued before the scope and settled on or after its first day: it is part of the 1510/2440 opening
  balance, and the kundreskontra as of the opening date has to agree with that balance (BFNAR 2013:2 kap. 9).
Declined: an invoice issued and settled before the imported years, and one issued after the scope's last day, paid or not:
no verifikat books it, and it would hold its number against a user who left that year out to start it here (crm#1660).

The years are the ones imported when the invoice is judged, not when its job was created (invoice_scope_now, crm#2002)."""

import re
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any, TypedDict

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)


class FiscalYearScope(TypedDict):
  """Inclusive ISO date bounds (YYYY-MM-DD) of the migrated fiscal years."""

  start: str
  end: str


class MigrationJobScope(TypedDict, total=False):
  """migration_jobs.fiscal_year_scope. A scope built from SIE imports without bounds has none."""

  start: str
  end: str
  allSupplierInvoices: bool
  """The member's request, for this sync, for Fortnox's paid supplier invoices too (crm#1114)."""


def invoice_within_scope(dto: Mapping[str, Any], scope: Mapping[str, Any] | None) -> bool:
  """Whether the invoice should be imported under `scope`: everything, without fiscal-year bounds. An issue date that is
  not a calendar day is kept: dropping it silently would hide a mapper defect behind a plausible skip count. Without a
  payment date the issue date alone decides."""
  if not scope or not scope.get("start") or not scope.get("end"):
    return True
  issued = _iso_day(dto.get("issueDate"))
  if issued is None:
    return True
  if issued > scope["end"]:
    return False
  payment = dto.get("paymentStatus") or {}
  if not payment.get("paid") or issued >= scope["start"]:
    return True
  settled = _iso_day(payment.get("lastPaymentDate"))
  return settled is not None and settled >= scope["start"]


def _iso_day(value: Any) -> str | None:
  """The YYYY-MM-DD part of an ISO date or timestamp, None unless it is a real calendar day: 2025-02-30 must fall into
  the "unreadable, keep" path, not into a lexical comparison."""
  day = value[:10] if isinstance(value, str) else ""
  if not _ISO_DATE.fullmatch(day):
    return None
  try:
    date.fromisoformat(day)
  except ValueError:
    return None
  return day


def _day_text(value: Any) -> str:
  return value.isoformat() if isinstance(value, date) else value


def fiscal_year_scope_from_imports(rows: Sequence[Mapping[str, Any]] | None) -> FiscalYearScope | None:
  """The earliest start to the latest end of the company's completed SIE imports. None when nothing has been imported or a
  row lacks bounds: the caller imports everything rather than guessing."""
  if not rows or any(not row["fiscal_year_start"] or not row["fiscal_year_end"] for row in rows):
    return None
  return {"start": min(_day_text(row["fiscal_year_start"]) for row in rows), "end": max(_day_text(row["fiscal_year_end"]) for row in rows)}


def invoice_scope_now(stored: MigrationJobScope | None, imported: FiscalYearScope | None) -> MigrationJobScope | None:
  """The scope a job's invoices are judged by now: the bounds of the years imported at this moment, with the job's own
  request for Fortnox's paid supplier invoices kept. The stored bounds stand in only when no import has bounds to read."""
  if imported is None:
    return stored
  return {**(stored or {}), "start": imported["start"], "end": imported["end"]}
