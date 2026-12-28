"""The latestSentDeliveryDocumentId cases (3) of src/lib/invoices/__tests__/invoice-pdf-source.test.ts: the archived file a
verifikat takes is a server-side reader here (api.bookkeeping.delivered_invoice_document); the module's other cases are
apps/web/src/lib/invoices/invoice-pdf-source.test.ts, with what the download serves for the same history."""

from typing import Any

from api.bookkeeping.delivered_invoice_document import latest_sent_delivery_document_id

DOCUMENT_ID = "a1b2c3d4-e5f6-4708-89ab-cdef01234567"


def email_delivery(**overrides: Any) -> dict[str, Any]:
  return {"id": "delivery-1", "status": "sent", "document_attachment_id": DOCUMENT_ID, "sent_at": "2026-07-23T09:15:00.000Z", **overrides}


class TestLatestSentDeliveryDocumentId:
  def test_takes_the_latest_sent_at_not_the_first_row_listed(self) -> None:
    # Created last but sent earlier: list order is created_at, not sent_at.
    deliveries = [
      email_delivery(id="created-last", document_attachment_id="earlier-send", sent_at="2026-11-20T08:00:00.000Z"),
      email_delivery(id="created-first", document_attachment_id="later-send", sent_at="2026-11-25T16:33:41.000Z"),
    ]
    assert latest_sent_delivery_document_id(deliveries) == "later-send"

  def test_keeps_the_emailed_copy_past_a_later_manual_mark(self) -> None:
    deliveries = [
      email_delivery(id="manual", status="marked_sent", document_attachment_id=None, sent_at="2026-11-26T09:00:00.000Z"),
      email_delivery(id="emailed"),
    ]
    assert latest_sent_delivery_document_id(deliveries) == DOCUMENT_ID

  def test_is_none_when_no_delivery_completed_as_sent_with_a_file(self) -> None:
    assert latest_sent_delivery_document_id([]) is None
    deliveries = [
      email_delivery(status="failed", document_attachment_id=None, sent_at=None),
      email_delivery(status="pending", sent_at=None),
      email_delivery(status="marked_sent", document_attachment_id=None),
    ]
    assert latest_sent_delivery_document_id(deliveries) is None
