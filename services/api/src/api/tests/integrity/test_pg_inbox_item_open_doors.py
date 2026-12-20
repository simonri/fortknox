"""Port of tests/pg/inbox-item-open-doors.pg.test.ts: one company with one inbox item in every shape, and every reader of
"still open" asked about the same rows on real Postgres: the Inkorg list, the v1 list and its unprocessed_only,
gnubok_list_inbox_items and its unprocessed_only, the Hem count, the attach picker, the agent's candidates and
gnubok_list_unmatched_documents. One definition (lib/documents/inbox-item-state.ts), so one answer: an item is open
while nothing holds it and Arkiv did not take it. A verifikat that holds its document holds it, stamp or not, until that
verifikat is reversed. The document readers ask one thing more: a link is permanent, so a document on a reversed
verifikat is open but can go on no other verifikat.

What runs: the attach picker (GET /documents/inbox-available through the `client` fixture, whose user owns the
company). What waits (needs_stub): the v1 list (api.documents.inbox_item_actions.list_inbox_items_page reads
public_api's decodeDefaultCursor), the Inkorg stage (documents' itemStage), the Hem count and the agent's candidates (agent's countInboxDocuments and
findUnderlagCandidates), the two MCP tools (mcp's tool registry), and the pair cases, which go through agent's
followInvoiceWithReceipt (POST /api/inkorg/items/{id}/companion is a thin wrapper of it, so the cases call the
operation) and the extension's GET /items `pairing` of purchasing's extension delta. The PostgREST shim the TS ran
through has no counterpart: the services take the session.
"""

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from api.agent.service import count_inbox_documents, find_underlag_candidates, follow_invoice_with_receipt
from api.documents.inbox_convert import OperationContext
from api.documents.inbox_item_actions import list_inbox_items_page
from api.documents.service import item_stage
from api.mcp.service import execute_gnubok_tool
from api.models.user import User
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  insert_company,
  insert_company_member,
  insert_fiscal_period,
  insert_posted_journal_entry,
  insert_transaction,
  scalar,
  seed_company,
  set_active_company,
)
from api.tests.purchasing.inbox_harness import body_of, make_ctx, make_request, route
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TOOLS = "api.mcp.service.execute_gnubok_tool"
COMPANION = "api.agent.service.follow_invoice_with_receipt"

READING: dict[str, Any] = {
  "documentKind": "receipt",
  "supplier": {"name": "Butiken AB"},
  "invoice": {"invoiceDate": "2026-03-02", "currency": "SEK"},
  "totals": {"total": 500},
}

Shape = Literal["open", "held", "held_by_reversed", "routed", "matched", "stamped", "converted"]
OPEN = ["held_by_reversed", "open"]


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def document(session: AsyncSession, company_id: UUID, user_id: UUID, journal_entry_id: UUID | None = None) -> UUID:
  document_id = uuid4()
  await run(
    session,
    """INSERT INTO document_attachments (id, company_id, user_id, storage_path, file_name, sha256_hash, mime_type, journal_entry_id)
       VALUES (:id, :c, :u, :path, 'kvitto.pdf', :sha, 'application/pdf', :je)""",
    id=document_id,
    c=company_id,
    u=user_id,
    path=f"{company_id}/{document_id}.pdf",
    sha=f"sha-{document_id}",
    je=journal_entry_id,
  )
  return document_id


async def company_settings(session: AsyncSession, seeded: Seeded) -> None:
  await run(
    session,
    """INSERT INTO company_settings (user_id, company_id, entity_type, accounting_method, vat_registered, company_name)
       VALUES (:u, :c, 'aktiebolag', 'accrual', true, 'Bolaget AB')""",
    u=seeded.user_id,
    c=seeded.company_id,
  )


async def posted(session: AsyncSession, seeded: Seeded, description: str, voucher_number: int) -> UUID:
  return await insert_posted_journal_entry(
    session,
    seeded,
    voucher_number=voucher_number,
    entry_date=date(2026, 3, 2),
    description=description,
    lines=(Line("6110", 500, 0), Line("1930", 0, 500)),
  )


@dataclass(frozen=True, slots=True)
class World:
  seeded: Seeded
  ids: dict[Shape, UUID]

  def name_of(self, item_id: Any) -> str:
    return next((name for name, value in self.ids.items() if str(value) == str(item_id)), str(item_id))

  def names(self, item_ids: list[Any]) -> list[str]:
    return sorted(self.name_of(i) for i in item_ids)


@pytest_asyncio.fixture
async def world(session: AsyncSession, user: User) -> World:
  """beforeAll: the `client` fixture's user owns the company, so the session routes read it."""
  company_id = await insert_company(session, user.id)
  await insert_company_member(session, company_id, user.id, "owner")
  await set_active_company(session, user.id, company_id)
  seeded = Seeded(user.id, company_id, await insert_fiscal_period(session, user.id, company_id))
  await company_settings(session, seeded)
  supplier = await scalar(
    session,
    """INSERT INTO suppliers (user_id, company_id, name, supplier_type, default_currency)
       VALUES (:u, :c, 'Butiken AB', 'swedish_business', 'SEK') RETURNING id""",
    u=user.id,
    c=company_id,
  )
  invoice = await scalar(
    session,
    """INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
                                      status, currency, subtotal, vat_amount, total, remaining_amount)
       VALUES (:u, :c, :s, 1, 'F-1', '2026-03-02', '2026-04-01', 'registered', 'SEK', 400, 100, 500, 500) RETURNING id""",
    u=user.id,
    c=company_id,
    s=supplier,
  )
  row = await insert_transaction(session, company_id, user.id, amount=-500, transaction_date=date(2026, 3, 2))
  held = await posted(session, seeded, "Håller dokumentet", 1)
  reversed_entry = await posted(session, seeded, "Återförd", 2)
  stamp = await posted(session, seeded, "Stämplad", 3)
  await run(session, "UPDATE journal_entries SET status = 'reversed' WHERE id = :id", id=reversed_entry)

  async def item(document_id: UUID, **columns: Any) -> UUID:
    item_id = uuid4()
    names = list(columns)
    await run(
      session,
      f"""INSERT INTO invoice_inbox_items (id, company_id, user_id, document_id, status, source, extracted_data{"".join(f", {n}" for n in names)})
          VALUES (:id, :c, :u, :doc, 'received', 'upload', CAST(:reading AS jsonb){"".join(f", :{n}" for n in names)})""",
      id=item_id,
      c=company_id,
      u=user.id,
      doc=document_id,
      reading=json.dumps(READING),
      **columns,
    )
    return item_id

  async def doc(journal_entry_id: UUID | None = None) -> UUID:
    return await document(session, company_id, user.id, journal_entry_id)

  ids: dict[Shape, UUID] = {
    "open": await item(await doc()),
    "held": await item(await doc(held)),
    "held_by_reversed": await item(await doc(reversed_entry)),
    "routed": await item(await doc(), routed_to_arkiv_at=datetime(2026, 3, 3, 10, tzinfo=UTC), routed_doc_type="bank_statement"),
    "matched": await item(await doc(), matched_transaction_id=row),
    "stamped": await item(await doc(), created_journal_entry_id=stamp),
    "converted": await item(await doc(), created_supplier_invoice_id=invoice),
  }
  return World(seeded, ids)


def op_context(session: AsyncSession, seeded: Seeded) -> OperationContext:
  return OperationContext(session=session, company_id=seeded.company_id, user_id=seeded.user_id, log=structlog.get_logger("test"))


async def inkorg_items(session: AsyncSession, seeded: Seeded) -> list[dict[str, Any]]:
  ctx, _, _ = make_ctx(session, seeded.company_id, seeded.user_id)
  response = await route("GET", "/items")(make_request("GET", "/items"), ctx)
  return body_of(response)["data"]["items"]


async def tool(session: AsyncSession, seeded: Seeded, name: str, args: dict[str, Any]) -> dict[str, Any]:
  return await execute_gnubok_tool(session, name, args, str(seeded.company_id), str(seeded.user_id), {"type": "api_key"})


class TestEveryReaderOfAnOpenItem:
  # item_stage is ported (documents.delta.02); the Inkorg read still waits for the Arkiv flag.
  @pytest.mark.needs_stub("api.arkiv.service.is_arkiv_section_enabled")
  async def test_the_inkorg_reads_the_stage_the_same_way(self, session: AsyncSession, world: World) -> None:
    items = await inkorg_items(session, world.seeded)
    stages = {world.name_of(item["id"]): item_stage(item) for item in items}
    assert stages == {
      "open": "needs_action",
      "held": "booked",
      "held_by_reversed": "needs_action",
      "routed": "needs_action",
      "matched": "linked",
      "stamped": "booked",
      "converted": "booked",
    }

  @pytest.mark.needs_stub("api.public_v1.service.decode_default_cursor")
  async def test_v1_processed_is_the_opposite_of_open_and_unprocessed_only_lists_the_open_items(self, session: AsyncSession, world: World) -> None:
    every = await list_inbox_items_page(op_context(session, world.seeded), {})
    assert every["ok"] and not every.get("dryRun"), every
    assert world.names([i["inbox_item_id"] for i in every["data"]["inbox_items"] if not i["processed"]]) == OPEN

    unprocessed = await list_inbox_items_page(op_context(session, world.seeded), {"unprocessed_only": "true"})
    assert unprocessed["ok"] and not unprocessed.get("dryRun"), unprocessed
    assert world.names([i["inbox_item_id"] for i in unprocessed["data"]["inbox_items"]]) == OPEN

  @pytest.mark.needs_stub(TOOLS)
  async def test_gnubok_list_inbox_items_the_same(self, session: AsyncSession, world: World) -> None:
    every = await tool(session, world.seeded, "gnubok_list_inbox_items", {})
    assert world.names([i["id"] for i in every["items"] if not i["processed"]]) == OPEN
    unprocessed = await tool(session, world.seeded, "gnubok_list_inbox_items", {"unprocessed_only": True})
    assert world.names([i["id"] for i in unprocessed["items"]]) == OPEN

  @pytest.mark.needs_stub("api.agent.service.count_inbox_documents")
  async def test_the_hem_count_counts_the_same_documents(self, session: AsyncSession, world: World) -> None:
    assert await count_inbox_documents(session, world.seeded.company_id) == len(OPEN)


class TestTheReadersThatOfferADocumentForAVerifikat:
  async def test_the_attach_picker_lists_the_open_item_whose_document_can_still_be_linked(self, client: httpx.AsyncClient, world: World) -> None:
    response = await client.get("/documents/inbox-available")
    assert response.status_code == 200, response.text
    assert [world.name_of(row["inbox_item_id"]) for row in response.json()["data"]] == ["open"]

  @pytest.mark.needs_stub("api.agent.service.find_underlag_candidates")
  async def test_the_agents_candidates_the_same(self, session: AsyncSession, world: World) -> None:
    candidates = await find_underlag_candidates(
      session,
      world.seeded.company_id,
      {"id": "tx", "date": "2026-03-02", "description": "Butiken", "merchant_name": "Butiken AB", "amount": -500, "currency": "SEK"},
    )
    assert [world.name_of(c["inbox_item_id"]) for c in candidates] == ["open"]

  @pytest.mark.needs_stub(TOOLS)
  async def test_gnubok_list_unmatched_documents_the_same(self, session: AsyncSession, world: World) -> None:
    answer = await tool(session, world.seeded, "gnubok_list_unmatched_documents", {})
    assert [world.name_of(i.get("inbox_item_id") or i.get("id")) for i in answer["items"]] == ["open"]


INVOICE: dict[str, Any] = {
  "documentKind": "supplier_invoice",
  "supplier": {"name": "Butiken AB"},
  "invoice": {"invoiceNumber": "F-1", "invoiceDate": "2026-03-02", "dueDate": "2026-04-01", "currency": "SEK"},
  "totals": {"subtotal": 400, "vatAmount": 100, "total": 500},
}
RECEIPT: dict[str, Any] = {**INVOICE, "documentKind": "receipt", "invoice": {"invoiceDate": "2026-03-02", "currency": "SEK"}}


@dataclass(frozen=True, slots=True)
class Purchase:
  seeded: Seeded
  entry: UUID
  invoice_document: UUID
  receipt_document: UUID
  invoice: UUID
  receipt: UUID


async def purchase(session: AsyncSession, held: Literal["invoice", "receipt", "third"], entry_status: Literal["posted", "reversed"] = "posted") -> Purchase:
  """An invoice and its receipt from one mail: `held` sits on a posted verifikat with no stamp. A third is one more
  receipt of the mail."""
  seeded = await seed_company(session)
  await company_settings(session, seeded)
  entry = await posted(session, seeded, "Bokad för hand", 1)
  if entry_status == "reversed":
    await run(session, "UPDATE journal_entries SET status = 'reversed' WHERE id = :id", id=entry)

  async def half(document_id: UUID, reading: Any) -> UUID:
    item_id = uuid4()
    await run(
      session,
      """INSERT INTO invoice_inbox_items (id, company_id, user_id, document_id, status, source, extracted_data, resend_email_id)
         VALUES (:id, :c, :u, :doc, 'received', 'email', CAST(:reading AS jsonb), 'mail-1')""",
      id=item_id,
      c=seeded.company_id,
      u=seeded.user_id,
      doc=document_id,
      reading=json.dumps(reading),
    )
    return item_id

  invoice_document = await document(session, seeded.company_id, seeded.user_id, entry if held == "invoice" else None)
  receipt_document = await document(session, seeded.company_id, seeded.user_id, entry if held == "receipt" else None)
  if held == "third":
    await half(await document(session, seeded.company_id, seeded.user_id, entry), RECEIPT)
  return Purchase(seeded, entry, invoice_document, receipt_document, await half(invoice_document, INVOICE), await half(receipt_document, RECEIPT))


async def followed(session: AsyncSession, p: Purchase) -> Any:
  outcome = await follow_invoice_with_receipt(session, p.seeded.company_id, p.seeded.user_id, str(p.invoice), str(p.receipt))
  assert outcome["ok"], outcome
  return outcome["data"]


async def book_directly(session: AsyncSession, p: Purchase, item: UUID) -> tuple[int, str]:
  ctx, _, _ = make_ctx(session, p.seeded.company_id, p.seeded.user_id)
  request = make_request(
    "POST",
    f"/items/{item}/book-direct",
    {
      "fiscal_period_id": str(p.seeded.fiscal_period_id),
      "entry_date": "2026-03-02",
      "description": "Köpet igen",
      "lines": [
        {"account_number": "6110", "debit_amount": 500, "credit_amount": 0},
        {"account_number": "1930", "debit_amount": 0, "credit_amount": 500},
      ],
    },
    query={"_id": str(item)},
  )
  response = await route("POST", "/items/:id/book-direct")(request, ctx)
  return response.status_code, bytes(response.body).decode()


async def entries_of(session: AsyncSession, company_id: UUID) -> list[str]:
  rows = await session.execute(text("SELECT id::text FROM journal_entries WHERE company_id = :c"), {"c": company_id})
  return list(rows.scalars())


async def document_on(session: AsyncSession, document_id: UUID) -> str | None:
  return await scalar(session, "SELECT journal_entry_id::text FROM document_attachments WHERE id = :id", id=document_id)


async def stamp_of(session: AsyncSession, item_id: UUID) -> str | None:
  return await scalar(session, "SELECT created_journal_entry_id::text FROM invoice_inbox_items WHERE id = :id", id=item_id)


async def listed(session: AsyncSession, p: Purchase, item_id: UUID) -> dict[str, Any]:
  return next(item for item in await inkorg_items(session, p.seeded) if item["id"] == str(item_id))


@pytest.mark.needs_stub(COMPANION)
class TestAHalfAVerifikatHoldsAndTheOtherHalfOfItsPurchase:
  async def test_the_screen_names_the_verifikat_the_action_lands_there_and_no_door_books_the_purchase_again(self, session: AsyncSession) -> None:
    p = await purchase(session, "invoice")

    pairing = (await listed(session, p, p.receipt))["pairing"]
    assert {k: pairing.get(k) for k in ("role", "booked_item_id", "booked_kind", "journal_entry_id")} == {
      "role": "booked_companion",
      "booked_item_id": str(p.invoice),
      "booked_kind": "invoice",
      "journal_entry_id": str(p.entry),
    }

    status, answer = await book_directly(session, p, p.receipt)
    assert status == 409, answer
    assert "INBOX_ITEM_PAIR_ALREADY_BOOKED" in answer
    assert await entries_of(session, p.seeded.company_id) == [str(p.entry)]

    assert await followed(session, p) == {"status": "completed", "journal_entry_id": str(p.entry), "transaction_id": None}
    assert await document_on(session, p.receipt_document) == str(p.entry)
    assert await stamp_of(session, p.receipt) == str(p.entry)
    assert await entries_of(session, p.seeded.company_id) == [str(p.entry)]
    assert await followed(session, p) == {"status": "already_done"}

  async def test_the_other_way_round_a_receipt_a_verifikat_holds_takes_its_open_invoice_along(self, session: AsyncSession) -> None:
    p = await purchase(session, "receipt")

    pairing = (await listed(session, p, p.invoice))["pairing"]
    assert {k: pairing.get(k) for k in ("role", "booked_item_id", "booked_kind", "journal_entry_id")} == {
      "role": "booked_companion",
      "booked_item_id": str(p.receipt),
      "booked_kind": "receipt",
      "journal_entry_id": str(p.entry),
    }

    assert await followed(session, p) == {"status": "completed", "journal_entry_id": str(p.entry), "transaction_id": None}
    assert await document_on(session, p.invoice_document) == str(p.entry)
    assert await stamp_of(session, p.invoice) == str(p.entry)

  async def test_a_third_document_of_the_mail_that_a_verifikat_holds_is_no_candidate(self, session: AsyncSession) -> None:
    # The pair stands at the door as on the screen.
    p = await purchase(session, "third")
    await run(
      session,
      """INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
         VALUES (:u, :c, '1930', 'Bank', 1, 'asset', 'debit'), (:u, :c, '6110', 'Kontorsmaterial', 6, 'expense', 'debit') ON CONFLICT DO NOTHING""",
      u=p.seeded.user_id,
      c=p.seeded.company_id,
    )

    pairing = (await listed(session, p, p.receipt))["pairing"]
    assert {k: pairing.get(k) for k in ("role", "invoice_item_id")} == {"role": "receipt", "invoice_item_id": str(p.invoice)}
    assert await followed(session, p) == {"status": "waiting", "reason": "invoice_not_booked"}

    status, answer = await book_directly(session, p, p.invoice)
    assert status == 200, answer
    entry = await stamp_of(session, p.invoice)
    assert entry
    assert await stamp_of(session, p.receipt) == entry, "the receipt follows its invoice"
    assert await document_on(session, p.receipt_document) == entry

  async def test_a_reversed_verifikat_holds_nothing_both_halves_are_open_one_purchase(self, session: AsyncSession) -> None:
    # On the screen and at the door.
    p = await purchase(session, "invoice", "reversed")

    pairing = (await listed(session, p, p.receipt))["pairing"]
    assert {k: pairing.get(k) for k in ("role", "invoice_item_id")} == {"role": "receipt", "invoice_item_id": str(p.invoice)}
    assert await followed(session, p) == {"status": "waiting", "reason": "invoice_not_booked"}
    assert await stamp_of(session, p.receipt) is None
