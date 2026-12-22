"""Port of tests/pg/customer-bank-match-doors.pg.test.ts (15 test blocks): one 1500 kr bank row, one open 1500 kr
invoice, through every door that matches them, on every shape a bank row can have.

The doors are the dashboard route, the v1 route on a real API key and the approval of a staged match. They all book
through book_customer_bank_match, so the row decides the answer and the door does not:

- a row a posted verifikat already books is refused and nothing is written: the bank account moves once;
- an ignored row is refused;
- a pointer at a verifikat that is no longer posted books no one;
- a free row books once, and every door leaves the same audit row and underlag.

Then the ways out the refusal names, each run for real: the row is undone, the same match books once and the ledger
agrees.

The session door runs its real route. Its cases that need the shared core are needs_stub, those it already answers run;
the v1 and staged doors are not ported (needs_stub). match_batch_allocate is behind the pin on two shapes (behind_pin).

The invoice comes from the create and mark-sent routes, where the TS staged a create_invoice operation and approved it.
What is not real, as in the TS: the invoice PDF's rendering and upload.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.agent.service import commit_pending_operation
from api.bookkeeping import engine
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.common.db import DBContext, set_session_context
from api.invoices import issue_and_book
from api.models.user import User
from api.reconciliation.bank_reconciliation import unlink_reconciliation
from api.reconciliation.match_batch_allocate import match_batch_allocate
from api.tests.banking.conftest import install as install_banking_owner_fakes
from api.tests.documents.test_pg_underlag_on_booking_doors import BANK_DATE, Seed, account, make_seed, run, sent_invoice
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, insert_transaction, scalar
from api.tests.invoicing.conftest import install as install_invoicing_owner_fakes
from api.tests.port_manifest import behind_pin
from api.transactions.categorize_core import categorize_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

AMOUNT = 1500
A_PERSON = CommitActor(type="user")
CORE = pytest.mark.needs_stub("api.invoices.service.book_customer_bank_match")
V1 = pytest.param("v1", marks=pytest.mark.needs_stub("route:POST /api/v1/companies/[companyId]/transactions/[id]/match-invoice"))
STAGED = pytest.param("staged", marks=pytest.mark.needs_stub("api.agent.service.commit_pending_operation"))
DOORS = pytest.mark.parametrize("door", ["session", V1, STAGED])
# The session route still books by itself (banking.delta.02): these answers come with book_customer_bank_match.
DOORS_OF_THE_CORE = pytest.mark.parametrize("door", [pytest.param("session", marks=CORE), V1, STAGED])
BATCH = behind_pin("db_objects", "function:match_batch_allocate", "the RPC reads the row's anchors, not its pointer alone")


@pytest.fixture(autouse=True)
def _outside(monkeypatch: pytest.MonkeyPatch) -> None:
  install_invoicing_owner_fakes(monkeypatch)
  install_banking_owner_fakes(monkeypatch)

  async def render(**_kw: Any) -> Any:
    return SimpleNamespace(buffer=b"%PDF-1.4 pg-real")

  async def no_storage(*_args: Any, **_kw: Any) -> Any:
    raise RuntimeError("pg-real: no storage")

  monkeypatch.setattr(issue_and_book, "render_invoice_pdf_buffer", render)
  monkeypatch.setattr(issue_and_book, "upload_document", no_storage)


@pytest_asyncio.fixture
async def s(session: AsyncSession, user: User) -> Seed:
  return await make_seed(session, user)


@pytest_asyncio.fixture
async def invoice(client: httpx.AsyncClient, session: AsyncSession, s: Seed) -> UUID:
  """A sent invoice of 1500 kr incl. moms, booked at issue, its PDF on the verifikat."""
  invoice_id = UUID(await sent_invoice(client, s))
  entry = await scalar(session, "SELECT journal_entry_id FROM invoices WHERE id = :id", id=invoice_id)
  assert entry is not None
  await run(
    session,
    """INSERT INTO document_attachments (user_id, company_id, uploaded_by, upload_source, storage_path, file_name, file_size_bytes, mime_type,
                                         sha256_hash, journal_entry_id)
       VALUES (:u, :c, :u, 'system', :path, 'faktura.pdf', 1024, 'application/pdf', :sha, :je)""",
    u=s.user_id,
    c=s.company_id,
    path=f"documents/{s.company_id}/{invoice_id}.pdf",
    sha="a" * 64,
    je=entry,
  )
  return invoice_id


@dataclass(frozen=True, slots=True)
class BankRow:
  tx: UUID
  entry: UUID | None
  """The verifikat that books the row, when one does."""


async def one(session: AsyncSession, sql: str, **params: Any) -> dict[str, Any]:
  return dict((await session.execute(text(sql), params)).mappings().one())


async def bank_row(client: httpx.AsyncClient, session: AsyncSession, s: Seed, shape: str) -> BankRow:
  """A 1500 kr row: free, stale_pointer, link_only, reconciliation, own_booking, other_pointer or ignored."""

  async def transaction(pointer: UUID | None = None) -> UUID:
    return await insert_transaction(
      session, s.company_id, s.user_id, transaction_date=BANK_DATE, amount=AMOUNT, cash_account_id=s.cash, journal_entry_id=pointer
    )

  if shape == "own_booking":
    await account(session, s.user_id, s.company_id, "3999", "Övriga rörelseintäkter", "revenue", "credit")
    tx = await transaction()
    # confirm_no_match: an open invoice covers the amount (the TS's invoiceMatchIntercept: false).
    answer = await client.post(f"/transactions/{tx}/categorize", json={"is_business": True, "category": "income_other", "confirm_no_match": True})
    assert answer.status_code == 200 and answer.json()["journal_entry_created"] is True, answer.text
    return BankRow(tx, await scalar(session, "SELECT journal_entry_id FROM transactions WHERE id = :id", id=tx))
  if shape in ("free", "ignored"):
    tx = await transaction()
    await run(session, "UPDATE transactions SET is_ignored = :ignored WHERE id = :id", ignored=shape == "ignored", id=tx)
    return BankRow(tx, None)

  entry = await insert_posted_journal_entry(
    session,
    Seeded(s.user_id, s.company_id, s.fiscal_period_id),
    voucher_number=9001,
    entry_date=BANK_DATE,
    description="Oberoende verifikat",
    lines=(Line("1930", debit_amount=AMOUNT), Line("3001", credit_amount=AMOUNT)),
  )
  tx = await transaction(None if shape == "link_only" else entry)
  await run(session, "UPDATE transactions SET is_business = true WHERE id = :id", id=tx)
  if shape == "link_only":
    await run(
      session,
      """INSERT INTO transaction_voucher_links (id, user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
         VALUES (:id, :u, :c, :tx, :je, :amount, 'bank_line')""",
      id=uuid4(),
      u=s.user_id,
      c=s.company_id,
      tx=tx,
      je=entry,
      amount=AMOUNT,
    )
  if shape == "reconciliation":
    await run(session, "UPDATE transactions SET reconciliation_method = 'manual' WHERE id = :id", id=tx)
  if shape == "stale_pointer":
    await run(session, "UPDATE journal_entries SET status = 'reversed' WHERE id = :id", id=entry)
  return BankRow(tx, entry)


async def approve(session: AsyncSession, s: Seed, operation_type: str, params: dict[str, str]) -> dict[str, Any]:
  """Stage an operation and approve it."""
  operation: Mapping[str, Any] = await one(
    session,
    """INSERT INTO pending_operations (user_id, company_id, operation_type, title, params)
       VALUES (:u, :c, :type, :type, CAST(:params AS jsonb)) RETURNING *""",
    u=s.user_id,
    c=s.company_id,
    type=operation_type,
    params=json.dumps(params),
  )
  return await run_with_actor(
    A_PERSON, lambda: commit_pending_operation(session, s.user_id, s.company_id, operation, commit_method="user_accept", actor={"type": "user"})
  )


@dataclass(frozen=True, slots=True)
class Answer:
  ok: bool
  code: str | None
  body: Any


async def match(client: httpx.AsyncClient, session: AsyncSession, s: Seed, door: str, tx: UUID, invoice_id: UUID) -> Answer:
  """One match through one door."""
  if door == "staged":
    result = await approve(session, s, "match_transaction_invoice", {"transaction_id": str(tx), "invoice_id": str(invoice_id)})
    return Answer(result["status"] == "committed", result.get("code"), result)
  prefix, headers = "", {}
  if door == "v1":
    prefix, headers = f"/v1/companies/{s.company_id}", {"Authorization": f"Bearer {s.api_key}", "Idempotency-Key": f"pg-{uuid4()}"}
  response = await client.post(f"{prefix}/transactions/{tx}/match-invoice", json={"invoice_id": str(invoice_id)}, headers=headers)
  body = response.json()
  return Answer(response.is_success, (body.get("error") or {}).get("code"), body)


async def uncategorize(client: httpx.AsyncClient, tx: UUID) -> int:
  return (await client.post(f"/transactions/{tx}/uncategorize")).status_code


async def bank_movement(session: AsyncSession, s: Seed) -> Decimal:
  """What the bank account moved after the sale: posted and reversed legs both count, as the ledger nets them."""
  return await scalar(
    session,
    """SELECT coalesce(sum(l.debit_amount - l.credit_amount), 0) FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
        WHERE e.company_id = :c AND e.status IN ('posted', 'reversed') AND l.account_number = '1930'""",
    c=s.company_id,
  )


async def entry_status(session: AsyncSession, entry: UUID | None) -> str:
  return await scalar(session, "SELECT status FROM journal_entries WHERE id = :id", id=entry)


async def snapshot(session: AsyncSession, s: Seed, tx: UUID, invoice_id: UUID) -> dict[str, Any]:
  entries = await session.execute(text("SELECT id, status FROM journal_entries WHERE company_id = :c"), {"c": s.company_id})
  return {
    "row": await one(session, "SELECT journal_entry_id, invoice_id, is_ignored, reconciliation_method FROM transactions WHERE id = :id", id=tx),
    "entries": {row.id: row.status for row in entries},
    "invoice": await one(session, "SELECT status, paid_amount, remaining_amount FROM invoices WHERE id = :id", id=invoice_id),
    "payments": await scalar(session, "SELECT count(*) FROM invoice_payments WHERE invoice_id = :id", id=invoice_id),
    "bank": await bank_movement(session, s),
  }


class TestACustomerMatchThroughEachDoor:
  @DOORS_OF_THE_CORE
  @pytest.mark.parametrize("shape", ["link_only", "reconciliation", "own_booking", "other_pointer"])
  async def test_refuses_a_booked_row_nothing_is_written_and_the_bank_moves_once(
    self, client: httpx.AsyncClient, session: AsyncSession, s: Seed, invoice: UUID, door: str, shape: str
  ) -> None:
    row = await bank_row(client, session, s, shape)
    before = await snapshot(session, s, row.tx, invoice)
    assert before["bank"] == AMOUNT

    answer = await match(client, session, s, door, row.tx, invoice)

    assert (answer.ok, answer.code) == (False, "MATCH_INVOICE_TX_ALREADY_BOOKED"), answer.body
    assert await snapshot(session, s, row.tx, invoice) == before
    assert await entry_status(session, row.entry) == "posted"

  @DOORS_OF_THE_CORE
  async def test_refuses_an_ignored_row_before_anything_posts(
    self, client: httpx.AsyncClient, session: AsyncSession, s: Seed, invoice: UUID, door: str
  ) -> None:
    row = await bank_row(client, session, s, "ignored")
    before = await snapshot(session, s, row.tx, invoice)

    answer = await match(client, session, s, door, row.tx, invoice)

    assert (answer.ok, answer.code) == (False, "BANK_ROW_IGNORED"), answer.body
    assert await snapshot(session, s, row.tx, invoice) == before

  @DOORS
  async def test_books_a_free_row_once_with_the_same_audit_row_and_underlag_on_every_door(
    self, client: httpx.AsyncClient, session: AsyncSession, s: Seed, invoice: UUID, door: str
  ) -> None:
    await self.books_once(client, session, s, invoice, door, "free")

  @DOORS_OF_THE_CORE
  async def test_books_a_stale_pointer_row_once_with_the_same_audit_row_and_underlag_on_every_door(
    self, client: httpx.AsyncClient, session: AsyncSession, s: Seed, invoice: UUID, door: str
  ) -> None:
    await self.books_once(client, session, s, invoice, door, "stale_pointer")

  async def books_once(self, client: httpx.AsyncClient, session: AsyncSession, s: Seed, invoice: UUID, door: str, shape: str) -> None:
    row = await bank_row(client, session, s, shape)
    start = await bank_movement(session, s)

    answer = await match(client, session, s, door, row.tx, invoice)

    assert answer.ok, answer.body
    after = await snapshot(session, s, row.tx, invoice)
    assert after["bank"] - start == AMOUNT
    assert (after["invoice"]["status"], after["payments"], after["row"]["invoice_id"]) == ("paid", 1, invoice)
    payment = after["row"]["journal_entry_id"]
    assert await one(session, "SELECT source_type, status FROM journal_entries WHERE id = :id", id=payment) == {
      "source_type": "invoice_paid",
      "status": "posted",
    }
    assert await one(
      session, "SELECT action, match_method, invoice_id FROM payment_match_log WHERE transaction_id = :tx AND action = 'matched'", tx=row.tx
    ) == {"action": "matched", "match_method": "manual_confirm", "invoice_id": invoice}
    assert await one(session, "SELECT file_name FROM document_attachments WHERE journal_entry_id = :id", id=payment) == {"file_name": "faktura.pdf"}

  @DOORS_OF_THE_CORE
  async def test_keeps_the_rows_own_category_never_a_guessed_one(
    self, client: httpx.AsyncClient, session: AsyncSession, s: Seed, invoice: UUID, door: str
  ) -> None:
    row = await bank_row(client, session, s, "free")
    await run(session, "UPDATE transactions SET category = 'income_products' WHERE id = :id", id=row.tx)

    answer = await match(client, session, s, door, row.tx, invoice)

    assert answer.ok, answer.body
    assert await scalar(session, "SELECT category FROM transactions WHERE id = :id", id=row.tx) == "income_products"

  @DOORS
  async def test_refuses_an_invoice_with_an_active_credit_note(
    self, client: httpx.AsyncClient, session: AsyncSession, s: Seed, invoice: UUID, door: str
  ) -> None:
    row = await bank_row(client, session, s, "free")
    await run(
      session,
      """INSERT INTO invoices (user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency, subtotal, vat_amount, total,
                               credited_invoice_id, creation_complete)
         SELECT user_id, company_id, customer_id, invoice_number || '-K', invoice_date, due_date, 'draft', currency, -subtotal, -vat_amount, -total,
                id, true
           FROM invoices WHERE id = :id""",
      id=invoice,
    )
    before = await snapshot(session, s, row.tx, invoice)

    answer = await match(client, session, s, door, row.tx, invoice)

    assert (answer.ok, answer.code) == (False, "MATCH_INVOICE_CREDIT_NOTE"), answer.body
    assert await snapshot(session, s, row.tx, invoice) == before

  @DOORS
  async def test_refuses_a_sent_invoice_that_already_carries_a_payment_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, s: Seed, invoice: UUID, door: str
  ) -> None:
    paid = await bank_row(client, session, s, "free")
    first = await match(client, session, s, door, paid.tx, invoice)
    assert first.ok, first.body
    # The status leak the guard exists for: the invoice reads open again.
    await run(session, "UPDATE invoices SET status = 'sent', paid_at = NULL, paid_amount = 0, remaining_amount = total WHERE id = :id", id=invoice)
    row = await bank_row(client, session, s, "free")
    before = await snapshot(session, s, row.tx, invoice)

    answer = await match(client, session, s, door, row.tx, invoice)

    assert (answer.ok, answer.code) == (False, "MATCH_INVOICE_ALREADY_HAS_PAYMENT_VOUCHER"), answer.body
    assert await snapshot(session, s, row.tx, invoice) == before


class TestAMatchThatStopsAfterTheVerifikatPosted:
  @DOORS_OF_THE_CORE
  async def test_a_payment_row_that_cannot_land_undoes_the_invoice_and_the_row_and_cancels_the_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, s: Seed, invoice: UUID, door: str
  ) -> None:
    row = await bank_row(client, session, s, "free")
    # The unique (transaction_id, invoice_id): the row already pays this invoice by a line with no verifikat, which the
    # hard guard does not read.
    await run(
      session,
      """INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, transaction_id)
         VALUES (:u, :c, :i, :d, 1, 'SEK', :tx)""",
      u=s.user_id,
      c=s.company_id,
      i=invoice,
      d=BANK_DATE,
      tx=row.tx,
    )
    before = await snapshot(session, s, row.tx, invoice)

    answer = await match(client, session, s, door, row.tx, invoice)

    assert (answer.ok, answer.code) == (False, "MATCH_INVOICE_DUPLICATE_PAYMENT"), answer.body
    after = await snapshot(session, s, row.tx, invoice)
    assert {k: after[k] for k in ("row", "invoice", "bank")} == {k: before[k] for k in ("row", "invoice", "bank")}
    assert [status for entry_id, status in after["entries"].items() if entry_id not in before["entries"]] == ["cancelled"]
    # The cancelled number is documented: no unexplained gap in the series.
    assert await scalar(session, "SELECT count(*) FROM voucher_gap_explanations WHERE company_id = :c", c=s.company_id) == 1


class TestTheWaysOutTheRefusalNames:
  @pytest.mark.parametrize("shape", ["own_booking", "other_pointer"])
  async def test_undone_through_uncategorize_the_same_match_books_once_and_the_bank_moves_once(
    self, client: httpx.AsyncClient, session: AsyncSession, s: Seed, invoice: UUID, shape: str
  ) -> None:
    """The row's own booking, and a verifikat booked elsewhere."""
    row = await bank_row(client, session, s, shape)
    start = await bank_movement(session, s)

    assert await uncategorize(client, row.tx) == 200

    answer = await match(client, session, s, "session", row.tx, invoice)
    assert answer.ok, answer.body
    assert await entry_status(session, row.entry) == "reversed"
    assert await bank_movement(session, s) - start == 0
    assert (await snapshot(session, s, row.tx, invoice))["invoice"]["status"] == "paid"

  @pytest.mark.needs_stub("api.agent.service.commit_pending_operation")
  async def test_own_booking_the_agent_stages_the_undo_approves_it_then_the_match(
    self, client: httpx.AsyncClient, session: AsyncSession, s: Seed, invoice: UUID
  ) -> None:
    row = await bank_row(client, session, s, "own_booking")
    start = await bank_movement(session, s)

    undo = await approve(session, s, "uncategorize_transaction", {"transaction_id": str(row.tx), "journal_entry_id": str(row.entry)})
    assert undo["status"] == "committed", undo

    answer = await match(client, session, s, "staged", row.tx, invoice)
    assert answer.ok, answer.body
    assert await bank_movement(session, s) - start == 0

  async def test_reconciliation_link_koppla_bort_leaves_the_verifikat_posted_and_the_soft_guard_then_names_it(
    self, client: httpx.AsyncClient, session: AsyncSession, s: Seed, invoice: UUID
  ) -> None:
    row = await bank_row(client, session, s, "reconciliation")

    unlinked = await unlink_reconciliation(session, s.company_id, str(row.tx), s.user_id)
    assert unlinked["success"] is True, unlinked
    assert await entry_status(session, row.entry) == "posted"

    # The verifikat still books the money, so the row opens but a second booking is the person's explicit choice, bound
    # to that verifikat.
    answer = await match(client, session, s, "session", row.tx, invoice)
    assert answer.code == "MATCH_INVOICE_POSSIBLE_DUPLICATE", answer.body
    assert answer.body["error"]["details"]["candidate"]["journal_entry_id"] == str(row.entry)

  async def test_an_ignored_row_restored_the_same_match_books_once(self, client: httpx.AsyncClient, session: AsyncSession, s: Seed, invoice: UUID) -> None:
    row = await bank_row(client, session, s, "ignored")
    start = await bank_movement(session, s)

    await run(session, "UPDATE transactions SET is_ignored = false WHERE id = :id", id=row.tx)

    answer = await match(client, session, s, "session", row.tx, invoice)
    assert answer.ok, answer.body
    assert await bank_movement(session, s) - start == AMOUNT

  async def test_a_samlingsverifikat_uncategorize_cannot_reach_the_row_a_storno_of_the_verifikat_releases_it(
    self, client: httpx.AsyncClient, session: AsyncSession, s: Seed, invoice: UUID
  ) -> None:
    row = await bank_row(client, session, s, "link_only")
    start = await bank_movement(session, s)

    assert await uncategorize(client, row.tx) == 400

    await run_with_actor(A_PERSON, lambda: engine.reverse_entry(session, s.company_id, s.user_id, str(row.entry)))
    answer = await match(client, session, s, "session", row.tx, invoice)
    assert answer.ok, answer.body
    assert await bank_movement(session, s) - start == 0


class TestMatchBatchAllocateReadsTheSameAnchors:
  async def allocate(self, session: AsyncSession, s: Seed, tx: UUID, invoice_id: UUID) -> dict[str, Any]:
    await set_session_context(session, DBContext(actor_type="system"))
    allocations = [{"kind": "customer_invoice", "invoice_id": str(invoice_id), "amount": AMOUNT}]
    return await match_batch_allocate(session, tx, allocations, s.company_id, s.user_id)

  @BATCH
  async def test_books_a_stale_pointer_once_and_takes_its_method_off(self, client: httpx.AsyncClient, session: AsyncSession, s: Seed, invoice: UUID) -> None:
    """The payment is no link Koppla bort can free."""
    row = await bank_row(client, session, s, "stale_pointer")
    await run(session, "UPDATE transactions SET reconciliation_method = 'auto_exact' WHERE id = :id", id=row.tx)
    start = await bank_movement(session, s)

    booked = await self.allocate(session, s, row.tx, invoice)

    assert booked["ok"] is True, booked
    assert await one(session, "SELECT journal_entry_id, reconciliation_method, is_business FROM transactions WHERE id = :id", id=row.tx) == {
      "journal_entry_id": UUID(booked["journal_entry_id"]),
      "reconciliation_method": None,
      "is_business": True,
    }
    assert await bank_movement(session, s) == start + AMOUNT

    assert (await unlink_reconciliation(session, s.company_id, str(row.tx), s.user_id))["success"] is False

  @pytest.mark.needs_stub("api.transactions.categorize_core.categorize_transaction")
  async def test_a_categorization_after_it_is_refused_and_books_nothing(self, client: httpx.AsyncClient, session: AsyncSession, s: Seed, invoice: UUID) -> None:
    """The end of the TS's stale-pointer case."""
    row = await bank_row(client, session, s, "stale_pointer")
    start = await bank_movement(session, s)
    assert (await self.allocate(session, s, row.tx, invoice))["ok"] is True

    second = await run_with_actor(
      A_PERSON,
      lambda: categorize_transaction(
        session,
        s.user_id,
        s.company_id,
        str(row.tx),
        {"is_business": True, "category": "income_other"},
        on_booked="refuse",
        invoice_match_intercept=False,
      ),
    )
    assert (second["ok"], second["code"]) == (False, "TRANSACTION_ALREADY_CATEGORIZED")
    assert await bank_movement(session, s) == start + AMOUNT

  @pytest.mark.parametrize(
    ("shape", "code"),
    [
      pytest.param("link_only", "BATCH_TX_ALREADY_BOOKED", marks=BATCH),
      ("reconciliation", "BATCH_TX_ALREADY_BOOKED"),
      pytest.param("ignored", "BANK_ROW_IGNORED", marks=BATCH),
    ],
  )
  async def test_refuses_the_row_in_the_rpc_itself(
    self, client: httpx.AsyncClient, session: AsyncSession, s: Seed, invoice: UUID, shape: str, code: str
  ) -> None:
    row = await bank_row(client, session, s, shape)
    before = await snapshot(session, s, row.tx, invoice)

    result = await self.allocate(session, s, row.tx, invoice)

    assert (result["ok"], result.get("code")) == (False, code)
    assert await snapshot(session, s, row.tx, invoice) == before
