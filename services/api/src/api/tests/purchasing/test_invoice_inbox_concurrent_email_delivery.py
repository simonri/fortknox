"""Port of concurrent-email-delivery.test.ts (5 cases, src/extensions/general/invoice-inbox/__tests__): Resend redelivers
a webhook that has not answered in time while the first run is still extracting, so two runs of one mail can meet at the
inbox insert.

The other delivery's row is a real row, so the insert meets the real unique index (company_id, resend_email_id,
resend_attachment_id). No AI entitlement means no extraction. The errors no row can cause (a violation whose row is gone,
one on an upload) are answered at repository.fetch.
"""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.supplier_invoices import upload_and_extract
from api.tests.banking.conftest import insert_document, insert_inbox_item
from api.tests.purchasing.conftest import fetch_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FILE = {"name": "kvitto.png", "buffer": bytes(8), "type": "image/png"}
EMAIL_META = {"from": "billing@supplier.example", "resendEmailId": "em_1", "resendAttachmentId": "att_1"}
UNIQUE_VIOLATION = {
  "code": "23505",
  "message": 'duplicate key value violates unique constraint "idx_invoice_inbox_items_company_resend_email_attachment"',
}


class Delivery:
  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.mirrored: list[Any] = []
    self.statements: list[str] = []
    self.answers: dict[str, upload_and_extract.repository.Fetched] = {}
    fetch = upload_and_extract.repository.fetch

    async def recording_fetch(s: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> Any:
      statement = " ".join(sql.split())
      self.statements.append(statement)
      return next((answer for start, answer in self.answers.items() if statement.startswith(start)), None) or await fetch(s, sql, params)

    async def no_capability(*_: Any, **__: Any) -> bool:
      return False

    async def mirror(*args: Any, **_: Any) -> None:
      self.mirrored.append(args)

    monkeypatch.setattr(upload_and_extract.repository, "fetch", recording_fetch)
    monkeypatch.setattr(upload_and_extract.capabilities, "has_capability", no_capability)
    monkeypatch.setattr(upload_and_extract, "mirror_extraction_to_document", mirror)

  async def run(
    self, document: UUID, email_meta: dict[str, Any] | None, source: upload_and_extract.Source = "email", matched_transaction_id: str | None = None
  ) -> dict[str, Any]:
    doc = {"id": str(document), "mime_type": "image/png"}
    return await upload_and_extract.process_archived_document(
      self.session, str(self.user.id), str(self.company), doc, FILE, source, email_meta, matched_transaction_id
    )

  def lookups(self) -> list[str]:
    return [s for s in self.statements if "resend_attachment_id = :a" in s]

  async def items(self) -> int:
    return (await self.session.execute(text("SELECT count(*) FROM invoice_inbox_items WHERE company_id = :c"), {"c": self.company})).scalar_one()


@pytest.fixture
def delivery(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Delivery:
  return Delivery(session, company, user, monkeypatch)


class TestOverlappingEmailDelivery:
  async def test_files_the_row_on_the_first_delivery(self, session: AsyncSession, company: UUID, user: User, delivery: Delivery) -> None:
    result = await delivery.run(await insert_document(session, company, user.id), EMAIL_META)
    assert result["status"] == "received"
    assert "duplicate" not in result
    row = await fetch_row(session, "invoice_inbox_items", result["inbox_item_id"])
    assert (row["resend_email_id"], row["resend_attachment_id"]) == ("em_1", "att_1")
    assert len(delivery.mirrored) == 1

  async def test_returns_the_row_the_other_delivery_filed_when_the_insert_hits_the_delivery_key(
    self, session: AsyncSession, company: UUID, user: User, delivery: Delivery
  ) -> None:
    document = await insert_document(session, company, user.id)
    key = {"resend_email_id": "em_1", "resend_attachment_id": "att_1"}
    reading = {"supplier": {"name": None}}
    # On its own archived copy: an item on this very document is taken over before the insert (crm#1413).
    filed = await insert_document(session, company, user.id)
    first = await insert_inbox_item(session, company, user.id, source="email", document_id=filed, extracted_data=json.dumps(reading), **key)

    result = await delivery.run(document, EMAIL_META)

    assert result == {
      "document_id": str(filed),
      "inbox_item_id": str(first),
      "status": "received",
      "extracted_data": reading,
      "matched_supplier_id": None,
      "matched_transaction_id": None,
      "extraction_skipped": True,
      "skip_reason": "duplicate_delivery",
      "page_count": None,
      "duplicate": True,
    }
    # Looked up by exactly the key that collided, scoped to the company.
    assert len(delivery.lookups()) == 1
    assert "company_id = CAST(:c AS uuid) AND resend_email_id = :e AND resend_attachment_id = :a" in delivery.lookups()[0]
    assert await delivery.items() == 1
    # The winner owns the reading on the document; the loser writes nothing.
    assert delivery.mirrored == []

  async def test_answers_the_filed_row_on_the_staged_path_too(
    self, session: AsyncSession, company: UUID, user: User, delivery: Delivery, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """Python-only: the TS's second insert (deferExtraction) resolves the collision the same way."""

    async def has_capability(*_: Any, **__: Any) -> bool:
      return True

    class Configured:
      configured = True
      capabilities = type("Capabilities", (), {"pdf_native": True})

    async def scheduled(*_: Any) -> None:
      raise AssertionError("the losing delivery schedules no extraction")

    monkeypatch.setattr(upload_and_extract.capabilities, "has_capability", has_capability)
    monkeypatch.setattr(upload_and_extract.ai_config, "get_ai_status", lambda: Configured)
    monkeypatch.setattr(upload_and_extract, "schedule_deferred_extraction", scheduled)
    document = await insert_document(session, company, user.id)
    first = await insert_inbox_item(session, company, user.id, source="email", document_id=document, resend_email_id="em_1", resend_attachment_id="att_1")
    result = await upload_and_extract.process_archived_document(
      session, str(user.id), str(company), {"id": str(document), "mime_type": "image/png"}, FILE, "email", EMAIL_META, None, {"deferExtraction": True}
    )
    assert (result["inbox_item_id"], result["skip_reason"]) == (str(first), "duplicate_delivery")

  async def test_still_throws_when_the_colliding_row_cannot_be_found(self, session: AsyncSession, company: UUID, user: User, delivery: Delivery) -> None:
    document = await insert_document(session, company, user.id)
    delivery.answers = {"INSERT INTO invoice_inbox_items": upload_and_extract.repository.Fetched(rows=[], error=UNIQUE_VIOLATION)}
    with pytest.raises(RuntimeError, match=r"^Failed to create inbox item: duplicate key"):
      await delivery.run(document, EMAIL_META)
    assert len(delivery.lookups()) == 1

  async def test_throws_any_other_insert_error_without_looking_for_a_delivery(
    self, session: AsyncSession, company: UUID, user: User, delivery: Delivery
  ) -> None:
    document = await insert_document(session, company, user.id)
    with pytest.raises(RuntimeError, match=r"^Failed to create inbox item: insert or update on table .* violates foreign key constraint"):
      await delivery.run(document, EMAIL_META, matched_transaction_id=str(uuid4()))
    assert delivery.lookups() == []

  async def test_throws_a_unique_violation_that_carries_no_delivery_key(self, session: AsyncSession, company: UUID, user: User, delivery: Delivery) -> None:
    document = await insert_document(session, company, user.id)
    delivery.answers = {"INSERT INTO invoice_inbox_items": upload_and_extract.repository.Fetched(rows=[], error=UNIQUE_VIOLATION)}
    with pytest.raises(RuntimeError, match=r"^Failed to create inbox item"):
      await delivery.run(document, None, "upload")
    assert delivery.lookups() == []
