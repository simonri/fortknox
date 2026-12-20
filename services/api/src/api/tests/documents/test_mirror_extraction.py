"""Port of src/lib/documents/inbox-extraction/__tests__/mirror-extraction.test.ts (10), a test added at the pin.

The subject is purchasing's (api.supplier_invoices.mirror_extraction, brought to the pin by purchasing.delta.08). The
TS read the update off a Supabase double; here the stamp is read back from the document row. The cases of the
provider-outage stamps wait for that chunk (needs_stub).
"""

from typing import Any

import pytest
from api.documents.extraction_status import derive_extraction_status
from api.documents.model_reading import is_model_extraction
from api.supplier_invoices import mirror_extraction
from api.supplier_invoices.mirror_extraction import extraction_stamp, mirror_extraction_to_document, provider_unavailable_attempt, provider_unavailable_stamp
from api.tests.documents.conftest import insert_doc, row
from api.tests.fixtures.pg import Seeded
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

needs_outage_stamps = pytest.mark.needs_stub("api.supplier_invoices.mirror_extraction.provider_unavailable_stamp")


async def stamped(session: AsyncSession, document_id: Any) -> dict[str, Any]:
  found = await row(session, "SELECT extracted_data, extraction_model, extracted_at FROM document_attachments WHERE id = :d", d=document_id)
  assert found is not None
  return found


class TestMirrorExtractionToDocument:
  async def test_writes_a_successful_extraction_with_the_model_that_answered(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded)
    await mirror_extraction_to_document(
      session, str(doc), {"data": {"supplier": {"name": "x"}}, "rawText": '{"supplier":{"name":"x"}}', "model": "google/gemma-4-31B-it"}
    )
    u = await stamped(session, doc)
    assert u["extracted_data"] == {"supplier": {"name": "x"}}
    assert u["extraction_model"] == "google/gemma-4-31B-it"
    assert u["extracted_at"] is not None

  async def test_writes_skipped_reason_with_no_data_for_inbox_and_ai_skip_reasons_alike(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded)
    await mirror_extraction_to_document(session, str(doc), {"data": {}, "rawText": None, "skipped": "no_ai_entitlement"})
    u = await stamped(session, doc)
    assert (u["extracted_data"], u["extraction_model"]) == (None, "skipped:no_ai_entitlement")
    await mirror_extraction_to_document(session, str(doc), {"data": {}, "rawText": None, "skipped": "ai_no_vision"})
    u = await stamped(session, doc)
    assert (u["extracted_data"], u["extraction_model"]) == (None, "skipped:ai_no_vision")

  async def test_writes_failed_no_raw_text_when_the_call_yielded_nothing_parseable(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded)
    await mirror_extraction_to_document(session, str(doc), {"data": {}, "rawText": None})
    u = await stamped(session, doc)
    assert (u["extracted_data"], u["extraction_model"]) == (None, "failed:no_raw_text")

  @needs_outage_stamps
  async def test_stamps_a_provider_outage_distinctly_never_as_failed_no_raw_text(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded)
    await mirror_extraction_to_document(session, str(doc), {"data": {}, "rawText": None, "failure": "provider_unavailable"})
    u = await stamped(session, doc)
    assert (u["extracted_data"], u["extraction_model"]) == (None, "failed:provider_unavailable")

  @needs_outage_stamps
  async def test_records_the_attempt_of_a_retried_provider_outage_in_the_stamp(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded)
    await mirror_extraction_to_document(session, str(doc), {"data": {}, "rawText": None, "failure": "provider_unavailable", "attempt": 3})
    assert (await stamped(session, doc))["extraction_model"] == "failed:provider_unavailable:3"

  async def test_keeps_failed_no_raw_text_for_every_failure_that_is_not_the_provider(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded)
    await mirror_extraction_to_document(session, str(doc), {"data": {}, "rawText": None, "failure": "error"})
    u = await stamped(session, doc)
    assert (u["extracted_data"], u["extraction_model"]) == (None, "failed:no_raw_text")

  async def test_never_throws_a_failed_update_is_logged_and_swallowed(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    warned: list[str] = []
    monkeypatch.setattr(mirror_extraction.log, "warn", lambda message, *_a: warned.append(message))
    # Not a document id the database takes: the write fails, the mirror does not.
    assert await mirror_extraction_to_document(session, "doc-1", {"data": {}, "rawText": None}) is None
    assert len(warned) == 1


class TestExtractionStamps:
  @needs_outage_stamps
  async def test_a_skip_wins_over_a_failure_and_a_reading_over_both(self) -> None:
    assert extraction_stamp({"data": {}, "rawText": None, "skipped": "sandbox", "failure": "provider_unavailable"}) == "skipped:sandbox"
    assert extraction_stamp({"data": {}, "rawText": "{}", "model": "m", "failure": "error"}) == "m"

  @needs_outage_stamps
  async def test_round_trips_the_attempt_through_the_stamp(self) -> None:
    assert provider_unavailable_stamp(1) == "failed:provider_unavailable"
    assert provider_unavailable_stamp(2) == "failed:provider_unavailable:2"
    assert provider_unavailable_attempt("failed:provider_unavailable") == 1
    assert provider_unavailable_attempt("failed:provider_unavailable:3") == 3
    assert provider_unavailable_attempt("failed:no_raw_text") is None
    assert provider_unavailable_attempt("failed:provider_unavailable:x") is None
    assert provider_unavailable_attempt(None) is None

  async def test_reads_as_a_reading_that_never_happened_everywhere_failed_does(self) -> None:
    for stamp in ("failed:provider_unavailable", "failed:provider_unavailable:3"):
      assert is_model_extraction(stamp) is False
      assert derive_extraction_status({"extracted_at": "2026-10-26T09:00:00Z", "extracted_data": None, "extraction_model": stamp}, True) == "failed"
