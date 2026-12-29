"""apply_delivery_report (src/lib/email/delivery-reports.ts has no TS test): the invoice delivery first, then the
reminder, then nothing, and a database error as DeliveryReportError. The two services are stood in
here by recording fakes (tests/invoicing runs them on Postgres)."""

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from api.invoices import delivery_provider_status
from api.mailer.delivery_reports import AppliedDeliveryReport, DeliveryReportError, ProviderDeliveryReport, apply_delivery_report
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.asyncio

REPORT = ProviderDeliveryReport(
  provider_message_id="msg-1", status="delivered", occurred_at="2026-10-17T12:05:00Z", detail="250 OK", recipients=["kund@example.se"]
)


class Rpc:
  def __init__(self, result: Any) -> None:
    self.result = result
    self.calls: list[tuple[Any, ...]] = []

  async def __call__(self, *args: Any) -> Any:
    self.calls.append(args[1:])
    if isinstance(self.result, BaseException):
      raise self.result
    return self.result


@pytest.fixture
def rpcs(monkeypatch: pytest.MonkeyPatch) -> tuple[Rpc, Rpc]:
  delivery, reminder = Rpc(None), Rpc(None)
  monkeypatch.setattr(delivery_provider_status, "apply_invoice_delivery_provider_event", delivery)
  monkeypatch.setattr(delivery_provider_status, "apply_invoice_reminder_provider_status", reminder)
  return delivery, reminder


class TestApplyDeliveryReport:
  async def test_records_on_the_invoice_delivery_first_and_never_asks_the_reminders(self, rpcs: tuple[Rpc, Rpc]) -> None:
    delivery, reminder = rpcs
    delivery.result = uuid4()
    assert await apply_delivery_report(None, "resend", REPORT) == AppliedDeliveryReport(applied="invoice_delivery", id=delivery.result)  # type: ignore[arg-type]
    occurred = datetime(2026, 10, 17, 12, 5, tzinfo=UTC)
    assert delivery.calls == [("resend", "msg-1", "delivered", occurred, "250 OK", ["kund@example.se"])]
    assert reminder.calls == []

  async def test_falls_through_to_the_reminder_with_the_callers_detail(self, rpcs: tuple[Rpc, Rpc]) -> None:
    delivery, reminder = rpcs
    reminder.result = uuid4()
    applied = await apply_delivery_report(None, "resend", REPORT, "annotated")  # type: ignore[arg-type]
    assert applied == AppliedDeliveryReport(applied="invoice_reminder", id=reminder.result)
    assert delivery.calls[0][4] == "annotated"
    assert reminder.calls == [("resend", "msg-1", "delivered", datetime(2026, 10, 17, 12, 5, tzinfo=UTC), "annotated")]

  async def test_matches_nothing_when_neither_carries_the_message_id(self, rpcs: tuple[Rpc, Rpc]) -> None:
    assert await apply_delivery_report(None, "resend", REPORT, None) == AppliedDeliveryReport(applied=None)  # type: ignore[arg-type]
    assert rpcs[1].calls[0][4] is None

  async def test_a_database_error_raises_so_the_provider_retries(self, rpcs: tuple[Rpc, Rpc]) -> None:
    delivery, reminder = rpcs
    delivery.result = DBAPIError("select", {}, Exception("connection reset"))
    with pytest.raises(DeliveryReportError, match="^invoice delivery report failed: connection reset$"):
      await apply_delivery_report(None, "resend", REPORT)  # type: ignore[arg-type]
    delivery.result = None
    reminder.result = DBAPIError("select", {}, Exception("deadlock detected"))
    with pytest.raises(DeliveryReportError, match="^reminder delivery report failed: deadlock detected$"):
      await apply_delivery_report(None, "resend", REPORT)  # type: ignore[arg-type]
