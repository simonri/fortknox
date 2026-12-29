"""Delivery reports, whichever provider sent the mail; port of src/lib/email/delivery-reports.ts.

Each provider's webhook verifies and parses its own payload into a ProviderDeliveryReport and hands it to
apply_delivery_report, which finds the mail it belongs to: an invoice delivery (invoice_deliveries) or a reminder
(invoice_reminders). Moving to another provider means a new parser and webhook route, nothing below.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.shared_types import InvoiceDeliveryProviderStatus
from api.invoices import delivery_provider_status


@dataclass(frozen=True, slots=True)
class ProviderDeliveryReport:
  provider_message_id: str
  status: InvoiceDeliveryProviderStatus
  occurred_at: str
  detail: str | None
  recipients: list[str]


@dataclass(frozen=True, slots=True)
class AppliedDeliveryReport:
  # None when the report matched no mail.
  applied: Literal["invoice_delivery", "invoice_reminder"] | None
  id: UUID | None = None


class DeliveryReportError(Exception):
  def __init__(self, target: str, message: str) -> None:
    super().__init__(f"{target} delivery report failed: {message}")
    self.name = "DeliveryReportError"


def _db_message(error: SQLAlchemyError) -> str:
  return str(error.orig) if isinstance(error, DBAPIError) and error.orig is not None else str(error)


def _occurred_at(report: ProviderDeliveryReport) -> datetime:
  try:
    return datetime.fromisoformat(report.occurred_at)
  except ValueError:
    # What Postgres answered the RPC for a value it could not read as timestamptz.
    raise DeliveryReportError("invoice", f'invalid input syntax for type timestamp with time zone: "{report.occurred_at}"') from None


class _ReportDetail:
  """The default of `detail`: the report's own (the TS's `detail = report.detail`)."""


REPORT_DETAIL = _ReportDetail()


async def apply_delivery_report(
  session: AsyncSession, provider: str, report: ProviderDeliveryReport, detail: str | None | _ReportDetail = REPORT_DETAIL
) -> AppliedDeliveryReport:
  """Record a report on the mail that carries its message id, invoice deliveries first. Raises DeliveryReportError
  on a database error, so the webhook answers 5xx and the provider retries. `detail` is the line stored with the
  status (the caller may annotate the provider's own); left out, the report's own."""
  stored_detail = report.detail if isinstance(detail, _ReportDetail) else detail
  occurred_at = _occurred_at(report)
  try:
    delivery = await delivery_provider_status.apply_invoice_delivery_provider_event(
      session, provider, report.provider_message_id, report.status, occurred_at, stored_detail, report.recipients
    )
  except SQLAlchemyError as error:
    raise DeliveryReportError("invoice", _db_message(error)) from error
  if delivery:
    return AppliedDeliveryReport(applied="invoice_delivery", id=delivery)

  try:
    reminder = await delivery_provider_status.apply_invoice_reminder_provider_status(
      session, provider, report.provider_message_id, report.status, occurred_at, stored_detail
    )
  except SQLAlchemyError as error:
    raise DeliveryReportError("reminder", _db_message(error)) from error
  if reminder:
    return AppliedDeliveryReport(applied="invoice_reminder", id=reminder)
  return AppliedDeliveryReport(applied=None)
