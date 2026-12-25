"""What the handover leaves behind when it stops half way, and the PDF it sends, over the real database, storage and fake provider.
The ports of src/lib/collections/__tests__/{open-case,case-document}.test.ts are invoicing.api.17 and .18's."""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.invoices import collections_open_case
from api.invoices.collections_case_document import HandoverDocumentError, read_archived_document
from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_open_case import open_collection_case, retry_submitted_case
from api.invoices.collections_port import Answer, CollectionsCallContext, Input
from api.invoices.collections_rows import read_rows
from api.models.user import User
from api.tests.invoicing.collections_world import CaseWorld, create_case_world, handover_document, retryable_error
from api.tests.invoicing.conftest import upsert_settings
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> CaseWorld:
  return await create_case_world(session, company, user.id)


async def hand_over(world: CaseWorld) -> dict[str, Any]:
  return await open_collection_case(world.deps(), {"invoiceId": world.invoice, "expectedRemaining": 1250})


async def cases(world: CaseWorld) -> list[dict[str, Any]]:
  return await read_rows(world.session, "SELECT * FROM collection_cases WHERE company_id = :c", c=world.company)


class TestAHandoverThatStopsHalfWay:
  async def test_the_submitted_case_is_committed_before_the_provider_is_called(self, world: CaseWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """The provider acts on the call: nothing that fails later in the request may take the claim out of the ledger."""
    order: list[str] = []
    commit, send = world.session.commit, world.adapter.open_case

    async def committing() -> None:
      order.append(f"commit {[c['submission_status'] for c in await cases(world)]}")
      await commit()

    async def sending(ctx: CollectionsCallContext, request: Input) -> Answer:
      order.append("send")
      return await send(ctx, request)

    monkeypatch.setattr(collections_open_case, "resolve_handover_document", handover_document)
    monkeypatch.setattr(world.session, "commit", committing)
    monkeypatch.setattr(world.adapter, "open_case", sending)
    assert (await hand_over(world))["registered"] is True
    assert order[:2] == ["commit ['submitted']", "send"]

  async def test_a_timeout_leaves_it_submitted_and_the_retry_repeats_the_same_request(self, world: CaseWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collections_open_case, "resolve_handover_document", handover_document)
    monkeypatch.setattr(collections_open_case, "read_archived_document", handover_document)
    world.adapter.open_failures.append(retryable_error())
    outcome = await hand_over(world)
    assert (outcome["ok"], outcome["registered"]) == (True, False)
    [case] = await cases(world)
    assert (case["submission_status"], case["is_open"], case["sync_error"]) == ("submitted", True, "CONNECTOR_UNREACHABLE")
    # The PDF's bytes stay in the archive.
    assert case["submission_request"]["request"]["document"]["base64"] == ""

    retried = await retry_submitted_case(world.session, case["id"], now=world.now, adapter_for=lambda _route: world.adapter)
    assert retried is not None and retried.registered
    first, second = world.adapter.sent("open_case")
    assert first == second
    [case] = await cases(world)
    assert (case["submission_status"], case["submission_attempts"], case["submission_request"]) == ("registered", 2, None)

  async def test_a_retry_without_an_adapter_raises_and_leaves_the_case_submitted(self, world: CaseWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """The provider may already hold the claim: a missing connector key neither closes the case nor erases its retry payload."""
    monkeypatch.setattr(collections_open_case, "resolve_handover_document", handover_document)
    monkeypatch.setattr(collections_open_case, "read_archived_document", handover_document)
    world.adapter.open_failures.append(retryable_error())
    await hand_over(world)
    [before] = await cases(world)

    with pytest.raises(CollectionsError) as raised:
      await retry_submitted_case(world.session, before["id"], now=world.now, adapter_for=lambda _route: None)
    assert raised.value.code == "COLLECTIONS_UNAVAILABLE"
    [case] = await cases(world)
    assert (case["submission_status"], case["is_open"], case["submission_attempts"]) == ("submitted", True, 2)
    assert case["submission_request"] == before["submission_request"] is not None

  async def test_a_missing_pdf_releases_the_reservation(self, world: CaseWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unavailable(*_: Any, **__: Any) -> None:
      raise HandoverDocumentError("COLLECTION_DOCUMENT_UNAVAILABLE", "gone")

    monkeypatch.setattr(collections_open_case, "resolve_handover_document", unavailable)
    assert (await hand_over(world))["code"] == "COLLECTION_DOCUMENT_UNAVAILABLE"
    assert (await cases(world), world.adapter.calls) == ([], [])

  async def test_an_invoice_with_a_case_is_not_handed_over_twice(self, world: CaseWorld) -> None:
    await world.open_case()
    outcome = await hand_over(world)
    assert (outcome["code"], [b["code"] for b in outcome["details"]["blocks"]]) == ("COLLECTION_NOT_ELIGIBLE", ["elig_open_case"])
    assert len(world.adapter.sent("open_case")) == 1


class TestTheDocument:
  async def test_a_send_whose_archive_cannot_be_read_is_rendered_archived_and_sent_and_reads_back_the_same(self, world: CaseWorld) -> None:
    await upsert_settings(world.session, world.company, world.user, company_name="Testbolaget AB", bankgiro="5050-1055")
    outcome = await hand_over(world)
    assert outcome["ok"] is True, outcome
    [request] = world.adapter.sent("open_case")
    document = request["document"]
    [archived] = await read_rows(
      world.session, "SELECT * FROM document_attachments WHERE company_id = :c AND sha256_hash = :h", c=world.company, h=document["sha256"]
    )
    assert (archived["file_name"], archived["upload_source"]) == (document["filename"], "system")
    read = await read_archived_document(world.session, world.company, archived["id"], document["sha256"])
    assert read.base64 == document["base64"]
    assert read.base64.startswith("JVBERi")
    with pytest.raises(HandoverDocumentError, match="recorded hash"):
      await read_archived_document(world.session, world.company, archived["id"], "0" * 64)
