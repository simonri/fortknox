"""Ports of src/lib/arkiv/__tests__/history.test.ts and src/app/api/arkiv/history/__tests__/route.test.ts. The audit trigger writes a
row of its own for every document a test inserts; those are told apart by their ids."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.arkiv import endpoints
from api.arkiv.history import HistoryEvent, list_archive_history
from api.tests.arkiv.conftest import insert, insert_activity
from api.tests.documents.conftest import anonymous, insert_classification, insert_doc
from api.tests.fixtures.pg import Seeded, seed_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Trail:
  """Audit rows written by the test, and the history without the trigger's own."""

  def __init__(self, session: AsyncSession, tenant: Seeded) -> None:
    self.session, self.tenant = session, tenant
    self.ids: set[str] = set()

  async def audit(self, action: str, document_id: UUID, at: str, old: dict[str, Any] | None, new: dict[str, Any] | None, **columns: Any) -> UUID:
    user = columns.pop("user_id", self.tenant.user_id)
    base = {"company_id": self.tenant.company_id, "table_name": "document_attachments", "action": action, "record_id": document_id, "user_id": user}
    row = await insert(self.session, "audit_log", **base, old_state=old, new_state=new, created_at=at, **columns)
    self.ids.add(f"audit:{row}")
    return row

  async def processing(self, event_type: str, document_id: UUID, at: str, actor: dict[str, Any]) -> None:
    row = {"company_id": self.tenant.company_id, "correlation_id": uuid4(), "aggregate_type": "Document", "aggregate_id": document_id}
    await insert(self.session, "processing_history", **row, event_type=event_type, payload={}, actor=actor, occurred_at=at)

  async def events(self, limit: int = 200) -> list[HistoryEvent]:
    found = await list_archive_history(self.session, self.tenant.company_id, limit)
    return [e for e in found if not e["id"].startswith("audit:") or e["id"] in self.ids]


@pytest.fixture
def trail(session: AsyncSession, tenant: Seeded) -> Trail:
  return Trail(session, tenant)


def at(clock: str) -> str:
  return f"2026-09-22T{clock}:00Z"


async def test_merges_the_audit_trail_the_classifications_the_processing_history_and_the_activities_newest_first_with_file_names(
  session: AsyncSession, tenant: Seeded, trail: Trail
) -> None:
  bitwarden = await insert_doc(session, tenant, file_name="Bitwarden.pdf")
  photo = await insert_doc(session, tenant, file_name="IMG_7484.jpg", mime_type="image/jpeg")
  notice = await insert_doc(session, tenant, file_name="Anmälan.pdf")
  heic = await insert_doc(session, tenant, file_name="IMG_7484.heic", mime_type="image/heic")
  bank = await insert_doc(session, tenant, file_name="psd2.json", mime_type="application/json")
  # A person's retype: the audit row is not the event, the classification row below is.
  read = {"pages_read_at": "x"}
  await trail.audit("UPDATE", bitwarden, at("14:02"), {"doc_type": "agreement.subscription", **read}, {"doc_type": "supplier_invoice", **read})
  # The classifier types and admits in one write: Arkiv admitted it.
  admitted = {"doc_type": "decision.skatteverket", "admission_state": "admitted", "file_name": "IMG_7484.jpg"}
  await trail.audit("UPDATE", photo, at("13:35"), {"doc_type": None, "admission_state": "held"}, admitted)
  # A person answers admission alone.
  await trail.audit("UPDATE", photo, at("13:34"), {"admission_state": "held"}, {"admission_state": "discarded"}, actor_label="Jakob")
  # The pipeline read it: the trigger says the uploader, the history says Arkiv.
  await trail.audit("UPDATE", photo, at("13:33"), {"pages_read_at": None}, {"pages_read_at": "x", "read_error": None})
  # A read that failed is not "read".
  await trail.audit("UPDATE", heic, at("13:32"), {"pages_read_at": None}, {"pages_read_at": "x", "read_error": "unsupported_mime"})
  await trail.audit("INSERT", photo, at("13:31"), None, {"file_name": "IMG_7484.jpg"}, actor_label="Jakob")
  # A bank response archived by the sync: a file, not a document.
  await trail.audit("INSERT", bank, at("13:30"), None, {"file_name": "psd2.json", "mime_type": "application/json"})
  # Arrived through a channel with nobody behind it.
  await trail.audit("INSERT", notice, at("13:20"), None, {"file_name": "Anmälan.pdf"}, user_id=None)
  await trail.processing("DocumentDuplicateSkipped", notice, at("13:40"), {"type": "system", "id": "resend-inbound"})
  await insert_activity(session, tenant, bitwarden, at=at("14:03"))
  await insert_activity(session, tenant, bank, at=at("13:30"))
  await insert_classification(session, tenant, bitwarden, doc_type="agreement.subscription", is_current=False, created_at=at("12:00"))
  await insert_classification(session, tenant, photo, doc_type="decision.skatteverket", created_at=at("13:35"))
  await insert_classification(session, tenant, bitwarden, doc_type="supplier_invoice", decided_by="human", created_at=at("14:02"))
  other = await seed_company(session)
  await insert_classification(session, other, await insert_doc(session, other))

  events = await trail.events()
  assert [(e["kind"], e["actor"]["kind"], e["actor"]["label"], e["document"] and e["document"]["file_name"], e["detail"]) for e in events] == [
    ("extracted", "arkiv", None, "Bitwarden.pdf", None),
    ("retyped", "user", None, "Bitwarden.pdf", "supplier_invoice"),
    ("duplicate", "system", "resend-inbound", "Anmälan.pdf", None),
    ("admitted", "arkiv", None, "IMG_7484.jpg", None),
    ("typed", "arkiv", None, "IMG_7484.jpg", "decision.skatteverket"),
    ("discarded", "user", "Jakob", "IMG_7484.jpg", None),
    ("read", "arkiv", None, "IMG_7484.jpg", None),
    ("ingested", "user", "Jakob", "IMG_7484.jpg", None),
    ("ingested", "system", None, "Anmälan.pdf", None),
    ("typed", "arkiv", None, "Bitwarden.pdf", "agreement.subscription"),
  ]
  assert len(await list_archive_history(session, tenant.company_id, 3)) == 3


async def test_names_a_removed_document_from_the_audit_row_and_lists_one_removal_per_document(trail: Trail) -> None:
  gone = uuid4()
  old = {"file_name": "TEST-kvitto.pdf", "mime_type": "application/pdf"}
  await trail.audit("DELETE", gone, "2026-09-24T16:06:02Z", old, None)
  await trail.audit("DELETE", gone, "2026-09-24T16:06:01Z", old, None)
  await trail.audit("INSERT", gone, "2026-09-24T15:34:00Z", None, {"file_name": "TEST-kvitto.pdf"})
  await trail.processing("ChannelQuestionAsked", gone, "2026-09-24T15:35:00Z", {"type": "system", "id": "whatsapp"})
  assert [(e["kind"], e["document"]) for e in await trail.events()] == [
    ("deleted", {"id": str(gone), "file_name": "TEST-kvitto.pdf"}),
    ("asked", {"id": str(gone), "file_name": "TEST-kvitto.pdf"}),
    ("ingested", {"id": str(gone), "file_name": "TEST-kvitto.pdf"}),
  ]


async def test_names_a_service_accounts_key_as_a_service_account_in_the_audit_trail_and_the_processing_history_alike(
  session: AsyncSession, tenant: Seeded, trail: Trail
) -> None:
  sponsor, owner = uuid4(), uuid4()
  documents = [await insert_doc(session, tenant, file_name=name) for name in ("faktura.pdf", "kvitto.pdf", "avtal.pdf")]
  for document, hour, actor_type, label, user in (
    (documents[0], "08", "service_account", "Nattlig synk", sponsor),
    (documents[1], "07", "api_key", "Integration", owner),
    (documents[2], "06", "mcp_oauth", "Claude (Anthropic)", owner),
  ):
    await trail.audit("INSERT", document, f"2026-10-16T{hour}:00:00Z", None, {}, actor_type=actor_type, actor_label=label, user_id=user)
  await trail.processing(
    "TransactionDocumentReplaced", documents[0], "2026-10-16T09:00:00Z", {"type": "service_account", "id": "key-sa", "label": "Nattlig synk"}
  )
  events = await trail.events()
  assert [(e["kind"], e["actor"]["kind"], e["actor"]["label"], e["document"] and e["document"]["file_name"]) for e in events] == [
    ("replaced", "service_account", "Nattlig synk", "faktura.pdf"),
    ("ingested", "service_account", "Nattlig synk", "faktura.pdf"),
    ("ingested", "api_key", "Integration", "kvitto.pdf"),
    ("ingested", "api_key", "Claude (Anthropic)", "avtal.pdf"),
  ]
  # The person a key acted for travels with it, for the attribution line.
  assert [e["actor"].get("user_id") for e in events[1:]] == [str(sponsor), str(owner), str(owner)]


async def test_raises_with_the_failing_read(session: AsyncSession, tenant: Seeded) -> None:
  await session.execute(text("ALTER TABLE processing_history RENAME COLUMN occurred_at TO occurred_at_gone"))
  with pytest.raises(RuntimeError, match='history read failed: column "occurred_at" does not exist'):
    await list_archive_history(session, tenant.company_id)


class TestRoute:
  async def test_answers_401_without_a_session(self, app: FastAPI, tenant: Seeded) -> None:
    assert (await anonymous(app, "GET", "/arkiv/history")).status_code == 401

  async def test_lists_the_company_history_for_every_company(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    # Outside both rollouts: the row the audit trigger wrote is the history.
    doc = await insert_doc(session, tenant)
    await insert_doc(session, await seed_company(session))
    res = await client.get("/arkiv/history")
    assert res.status_code == 200
    [event] = res.json()["data"]["events"]
    assert (event["kind"], event["document"]) == ("ingested", {"id": str(doc), "file_name": "hyresavtal.pdf"})

  async def test_is_500_with_a_message_when_the_read_fails(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(*_args: Any) -> Any:
      raise RuntimeError("history read failed: boom")

    monkeypatch.setattr(endpoints, "list_archive_history", fails)
    res = await client.get("/arkiv/history")
    assert res.status_code == 500
    assert isinstance(res.json()["error"], str) and "boom" not in res.text
