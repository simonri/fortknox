"""GET /dashboard/step-items (Fortknox-only: Accounted's StepItems read the tables through supabase-js): the predicate, order
and embedded rows of each kind, over real rows."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from api.reports import step_items
from api.reports.step_items import STEP_ITEM_KINDS, STEP_ITEMS_CAP
from api.tests.reports.conftest import Books

pytestmark = pytest.mark.asyncio

URL = "/dashboard/step-items"
OTHER = uuid4()


async def rows(client: httpx.AsyncClient, kind: str) -> list[dict[str, Any]]:
  res = await client.get(URL, params={"kind": kind})
  assert res.status_code == 200, res.text
  return res.json()["data"]


async def ids(client: httpx.AsyncClient, kind: str) -> list[str]:
  return [row["id"] for row in await rows(client, kind)]


def ago(days: float) -> str:
  return (datetime.now(UTC) - timedelta(days=days)).isoformat()


async def case(books: Books, invoice_id: str, **columns: Any) -> str:
  return await books.insert(
    "collection_cases",
    **{
      "invoice_id": invoice_id,
      "connection_id": str(uuid4()),
      "origin": "handover",
      "start_step": "reminder",
      "stage": "awaiting_decision",
      "claim_amount": 100,
      "bank_check": {},
      **columns,
    },
  )


async def test_a_session_is_required(anonymous: httpx.AsyncClient) -> None:
  assert (await anonymous.get(URL, params={"kind": "overdue"})).status_code == 401


@pytest.mark.parametrize("params", [{}, {"kind": "given"}, {"kind": "attest"}])
async def test_a_kind_it_does_not_read_is_refused(client: httpx.AsyncClient, books: Books, params: dict[str, str]) -> None:
  assert (await client.get(URL, params=params)).status_code == 400


@pytest.mark.parametrize("kind", STEP_ITEM_KINDS)
async def test_every_kind_answers_an_empty_company(client: httpx.AsyncClient, books: Books, kind: str) -> None:
  await books.role("viewer")
  assert await rows(client, kind) == []


async def test_overdue_invoices_soonest_first_with_their_customer(client: httpx.AsyncClient, books: Books) -> None:
  customer = await books.customer("Acme AB")
  later = await books.invoice(customer, "F2", 200, due_date="2025-03-01", remaining_amount=150)
  first = await books.invoice(customer, "F1", "100.50", due_date="2025-02-01", remaining_amount="100.50")
  await books.invoice(customer, "F3", 100, due_date="2999-01-01", remaining_amount=100)
  await books.invoice(customer, "F4", 100, due_date="2025-02-01", remaining_amount=0, status="paid")
  await books.invoice(customer, "F5", 100, due_date="2025-02-01", remaining_amount=100, company_id=OTHER)

  found = await rows(client, "overdue")
  assert found[0] == {
    "id": first,
    "invoice_number": "F1",
    "due_date": "2025-02-01",
    "remaining_amount": 100.5,
    "total": 100.5,
    "currency": "SEK",
    "customer": {"name": "Acme AB"},
  }
  assert [row["id"] for row in found] == [first, later]


class TestBankRows:
  async def _row(self, books: Books, day: str, **columns: Any) -> str:
    return await books.insert("transactions", **{"date": day, "description": f"Rad {day}", "amount": -100, "currency": "SEK", "is_ignored": False, **columns})

  async def test_the_untriaged_rows_oldest_first_and_the_matched_ones(self, client: httpx.AsyncClient, books: Books) -> None:
    second = await self._row(books, "2026-02-02", potential_invoice_id=str(uuid4()))
    first = await self._row(books, "2026-02-01")
    third = await self._row(books, "2026-02-03", potential_supplier_invoice_id=str(uuid4()))
    fourth = await self._row(books, "2026-02-04", potential_rot_rut_payout_request_id=str(uuid4()))
    await self._row(books, "2026-01-01", is_business=True)
    await self._row(books, "2026-01-02", is_ignored=True)
    await self._row(books, "2026-01-03", company_id=OTHER)

    found = await rows(client, "bank_rows")
    assert found[0] == {"id": first, "date": "2026-02-01", "description": "Rad 2026-02-01", "amount": -100, "currency": "SEK"}
    assert [row["id"] for row in found] == [first, second, third, fourth]
    assert await ids(client, "matches") == [second, third, fourth]

  async def test_to_book_reads_the_open_bank_rows(self, client: httpx.AsyncClient, books: Books) -> None:
    business = await self._row(books, "2026-02-02", is_business=True)
    untriaged = await self._row(books, "2026-02-01")
    await self._row(books, "2026-01-01", is_ignored=True)
    entry = await books.verifikat("2026-01-02", ("1930", 0, 100), ("6110", 100, 0))
    await self._row(books, "2026-01-02", is_business=True, journal_entry_id=entry)
    assert await ids(client, "to_book") == [untriaged, business]

  async def test_no_more_than_the_step_shows(self, client: httpx.AsyncClient, books: Books) -> None:
    for day in range(1, STEP_ITEMS_CAP + 3):
      await self._row(books, f"2026-02-{day:02d}")
    found = await rows(client, "bank_rows")
    assert (len(found), found[-1]["date"]) == (STEP_ITEMS_CAP, f"2026-02-{STEP_ITEMS_CAP:02d}")


class TestSkattekonto:
  async def _row(self, books: Books, day: str, **columns: Any) -> str:
    row = {"dedup_key": str(uuid4()), "transaktionsdatum": day, "transaktionstext": "Moms", "belopp_skatteverket": "-1200.50", "status": "booked"}
    return await books.insert("skattekonto_transactions", **{**row, **columns})

  async def test_the_open_rows_the_opening_balance_does_not_carry(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.verifikat("2026-01-01", ("1630", 500, 0), ("2010", 0, 500), source_type="opening_balance")
    late = await self._row(books, "2026-03-01")
    early = await self._row(books, "2026-02-01")
    before = await self._row(books, "2025-12-31")
    await self._row(books, "2026-02-01", status="upcoming")
    await self._row(books, "2026-02-01", is_ignored=True)

    found = await rows(client, "skattekonto")
    assert found[0] == {"id": early, "transaktionsdatum": "2026-02-01", "transaktionstext": "Moms", "belopp_skatteverket": -1200.5}
    assert [row["id"] for row in found] == [early, late]
    assert before not in {row["id"] for row in found}

  async def test_an_opening_balance_that_cannot_be_read_lists_every_open_row(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def fails(*_: Any) -> str:
      raise RuntimeError("no balance")

    monkeypatch.setattr(step_items, "read_skattekonto_opening_date", fails)
    before = await self._row(books, "2025-12-31")
    assert await ids(client, "skattekonto") == [before]


class TestCollections:
  async def test_the_payouts_still_waiting_for_the_books(self, client: httpx.AsyncClient, books: Books) -> None:
    async def payout(day: str, **columns: Any) -> str:
      row = {"connection_id": str(uuid4()), "provider_settlement_ref": day, "payment_date": day, "amount": "99.50", "currency": "SEK"}
      return await books.insert("collection_settlements", **{**row, "provider_status_ok": True, **columns})

    mapping = await payout("2026-02-02", status="needs_mapping", needs_mapping_reason="fee", bank_reference="BG 1")
    received = await payout("2026-02-01")
    await payout("2026-01-01", status="failed")

    found = await rows(client, "settlements")
    assert found[1] == {
      "id": mapping,
      "payment_date": "2026-02-02",
      "bank_reference": "BG 1",
      "provider_settlement_ref": "2026-02-02",
      "amount": 99.5,
      "currency": "SEK",
    }
    assert [row["id"] for row in found] == [received, mapping]

  async def test_the_collected_payments_with_their_invoice(self, client: httpx.AsyncClient, books: Books) -> None:
    invoice = await books.invoice(await books.customer("Acme AB"), "F1", 100)

    async def payment(day: str, invoice_id: str, **columns: Any) -> str:
      row = {"case_id": str(uuid4()), "invoice_id": invoice_id, "provider_payment_ref": day, "paid_at": day, "capital_paid": 100, "total": 100}
      return await books.insert("collection_collected_payments", **{**row, **columns})

    review = await payment("2026-02-02", invoice, status="needs_review", review_reason="excess")
    pending = await payment("2026-02-01", str(uuid4()))
    await payment("2026-01-01", invoice, status="ignored", review_reason="twin")

    found = await rows(client, "collected_payments")
    assert [(row["id"], row["invoice"]) for row in found] == [
      (pending, None),
      (review, {"invoice_number": "F1", "customer": {"name": "Acme AB"}}),
    ]
    assert found[1]["total"] == 100

  async def test_the_open_cases_waiting_for_a_decision_soonest_first(self, client: httpx.AsyncClient, books: Books) -> None:
    customer = await books.customer("Acme AB")
    invoice, *others = [await books.invoice(customer, f"F{n}", 100) for n in range(1, 5)]
    undated = await case(books, others[0])
    dated = await case(books, invoice, next_action_date="2026-02-01", outstanding_total="120.50", provider_case_number="K1")
    await case(books, others[1], stage="reminder")
    await case(books, others[2], is_open=False, closed_at="2026-02-01T00:00:00+00:00")

    found = await rows(client, "collection_decision")
    assert found[0] == {
      "id": dated,
      "invoice_id": invoice,
      "next_action_date": "2026-02-01",
      "outstanding_total": 120.5,
      "currency": "SEK",
      "provider_case_number": "K1",
      "invoice": {"invoice_number": "F1", "customer": {"name": "Acme AB"}},
    }
    assert [row["id"] for row in found] == [dated, undated]

  async def test_the_cases_to_look_at_are_never_listed_as_in_accounted(self, client: httpx.AsyncClient, books: Books) -> None:
    await case(books, await books.invoice(await books.customer(), "F1", 100), stage="reminder", sync_error="timeout")
    assert await rows(client, "collection_attention") == []


class TestDocuments:
  async def _document(self, books: Books, name: str, **columns: Any) -> str:
    row = {"file_name": name, "storage_path": name, "file_size_bytes": 1, "mime_type": "application/pdf", "sha256_hash": name, "created_at": ago(1)}
    return await books.insert("document_attachments", **{**row, **columns})

  async def test_the_held_documents_oldest_first(self, client: httpx.AsyncClient, books: Books) -> None:
    newer = await self._document(books, "b.pdf", admission_state="held")
    older = await self._document(books, "a.pdf", admission_state="held", created_at=ago(2))
    await self._document(books, "c.pdf")
    found = await rows(client, "held_documents")
    assert [(row["id"], row["file_name"]) for row in found] == [(older, "a.pdf"), (newer, "b.pdf")]

  async def test_the_recent_documents_the_model_could_not_place(self, client: httpx.AsyncClient, books: Books) -> None:
    async def classified(name: str, document: dict[str, Any] | None = None, **columns: Any) -> str:
      row = {"doc_type": "invoice", "confidence": 0.9, "relevance": "relevant", "decided_by": "model", "created_at": ago(1)}
      return await books.insert("document_classifications", document_id=await self._document(books, name, **(document or {})), **{**row, **columns})

    unsure = await classified("unsure.pdf", confidence=0.59)
    other = await classified("other.pdf", doc_type="other", created_at=ago(2))
    await classified("sure.pdf")
    await classified("edge.pdf", confidence=0.6)
    await classified("replaced.pdf", doc_type="other", is_current=False)
    await classified("human.pdf", doc_type="other", decided_by="human")
    await classified("ask.pdf", doc_type="other", relevance="ask")
    await classified("old.pdf", {"created_at": ago(61)}, doc_type="other")
    await classified("booked.pdf", {"journal_entry_id": str(uuid4())}, doc_type="other")
    await classified("line.pdf", {"journal_entry_line_id": str(uuid4())}, doc_type="other")

    found = await rows(client, "unclassified")
    assert [(row["id"], row["document_attachments"]["file_name"]) for row in found] == [(other, "other.pdf"), (unsure, "unsure.pdf")]
    assert set(found[0]) == {"id", "document_id", "created_at", "document_attachments"}

  async def test_the_readings_with_a_field_to_look_at(self, client: httpx.AsyncClient, books: Books) -> None:
    async def reading(**columns: Any) -> str:
      row = {"activity_id": str(uuid4()), "schema_type": "invoice", "schema_version": 1, "pass": "consensus", "payload": {}, "created_at": ago(1)}
      return await books.insert("document_extractions", document_id=await self._document(books, "x.pdf"), **{**row, **columns})

    asked = await reading(review_fields=["total"])
    await reading(review_fields=[])
    await reading(review_fields=["total"], is_current=False)
    found = await rows(client, "field_review")
    assert [(row["id"], row["document"]) for row in found] == [(asked, {"file_name": "x.pdf"})]


async def test_the_invoices_whose_latest_peppol_delivery_failed(client: httpx.AsyncClient, books: Books) -> None:
  customer = await books.customer("Acme AB")

  async def delivery(invoice_id: str, status: str, days: int) -> None:
    await books.insert(
      "peppol_deliveries",
      invoice_id=invoice_id,
      recipient_scheme="0007",
      recipient_identifier="5566778899",
      customization_id="c",
      profile_id="p",
      filename="f.xml",
      xml_payload="<x/>",
      xml_sha256="0" * 64,
      status=status,
      retention_expires_at="2040-01-01",
      created_at=ago(days),
    )

  later = await books.invoice(customer, "F2", 200, invoice_date="2026-05-02")
  first = await books.invoice(customer, "F1", 100, invoice_date="2026-05-01")
  arrived = await books.invoice(customer, "F3", 100)
  await delivery(first, "failed", 1)
  await delivery(later, "no_route", 2)
  await delivery(arrived, "failed", 2)
  await delivery(arrived, "submission_accepted", 1)

  found = await rows(client, "peppol_failed")
  assert found[0] == {"id": first, "invoice_number": "F1", "invoice_date": "2026-05-01", "total": 100, "currency": "SEK", "customer": {"name": "Acme AB"}}
  assert [row["id"] for row in found] == [first, later]


async def test_the_open_deadlines_that_need_action_or_are_late(client: httpx.AsyncClient, books: Books) -> None:
  async def deadline(day: str, **columns: Any) -> str:
    row = {"title": f"Moms {day}", "due_date": day, "deadline_type": "tax", "priority": "normal", "source": "system", "is_completed": False}
    return await books.insert("deadlines", **{**row, "status": "action_needed", **columns})

  soon = await deadline("2026-02-02")
  late = await deadline("2026-02-01", status="overdue")
  await deadline("2026-01-01", status="upcoming")
  await deadline("2026-01-01", is_completed=True)
  await deadline("2026-01-01", dismissed_at=ago(1))
  found = await rows(client, "deadlines")
  assert found == [{"id": late, "title": "Moms 2026-02-01", "due_date": "2026-02-01"}, {"id": soon, "title": "Moms 2026-02-02", "due_date": "2026-02-02"}]


async def test_the_missed_agreement_payments_with_their_agreement(client: httpx.AsyncClient, books: Books) -> None:
  agreement = await books.insert("agreements", kind="lease", title="Billeasing", counterparty_name="Volvofinans", origin="manual")

  async def obligation(day: str, **columns: Any) -> str:
    row = {"agreement_id": agreement, "kind": "payment", "due_on": day, "amount": "4500.00", "status": "missed"}
    return await books.insert("agreement_obligations", **{**row, **columns})

  later = await obligation("2026-02-02")
  first = await obligation("2026-02-01")
  await obligation("2026-01-01", status="expected")
  found = await rows(client, "agreement_missed")
  assert found[0] == {
    "id": first,
    "agreement_id": agreement,
    "due_on": "2026-02-01",
    "amount": 4500,
    "currency": "SEK",
    "agreement": {"title": "Billeasing", "counterparty_name": "Volvofinans"},
  }
  assert [row["id"] for row in found] == [first, later]
