"""Port of tests/pg/underlag-on-booking-doors.pg.test.ts: one bank row with a document pinned to it and an inbox item
matched to it, through every door that books the row, on real Postgres. Whatever the door, the verifikat that books the
row carries both documents and the item is stamped (BFL 5 kap 6-7 §: a verifikation refers to its underlag). The step is
propagate_underlag_for_booked_transaction.

What the doors must not do, on the same fixtures: move a document that already sits on another verifikat, or anchor a
superseded version.

No ported door takes the step yet. The batch match and the expense payout take it themselves at the pin, so their cases
are expected failures (behind_pin) until their delta chunks close; TestTheDoorsBookTheRow makes the same calls and asks
only for the booking, so those cases fail on the underlag and nothing else. The other doors hand the booking to functions
that are not ported (needs_stub): bookCustomerBankMatch and bookSupplierBankMatch behind the match routes, the latter also
for the debit of a signed payment order, bookInboxItemDirectly behind book-direct, and commitPendingOperation behind the
approval of a staged match.

The session doors run their real routes, signed in as the test user. The invoices come from the create and mark-sent
routes, where the TS staged a create_invoice operation and approved it (agent's commitPendingOperation, a stub).
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import structlog
from api.agent.service import commit_pending_operation
from api.api_keys.service import generate_api_key
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.common.logger import create_logger
from api.invoices import issue_and_book
from api.invoices.service import book_supplier_bank_match
from api.models.user import User
from api.supplier_invoices.create import create_supplier_invoice
from api.tests.banking.conftest import install as install_banking_owner_fakes
from api.tests.fixtures.pg import insert_cash_account, insert_company, insert_company_member, insert_fiscal_period, scalar, set_active_company
from api.tests.invoicing.conftest import install as install_invoicing_owner_fakes
from api.tests.port_manifest import behind_pin
from api.tests.purchasing.inbox_harness import body_of, make_ctx, make_request, route
from api.tests.purchasing.purchasing_fakes import install as install_purchasing_owner_fakes
from api.transactions.match_batch import match_transaction_batch
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

THE_STEP = "the door propagates the row's underlag"
CUSTOMER_DOOR = pytest.mark.needs_stub("api.invoices.service.book_customer_bank_match")
SUPPLIER_DOOR = pytest.mark.needs_stub("api.invoices.service.book_supplier_bank_match")
BATCH = behind_pin("files", "src/lib/transactions/match-batch.ts", THE_STEP)
EXPENSE_PAYOUT = behind_pin("files", "src/lib/expenses/expense-claim-actions.ts", THE_STEP)
BOOK_DIRECT = pytest.mark.needs_stub("api.agent.service.book_inbox_item_directly")
V1_CUSTOMER_DOOR = pytest.mark.needs_stub("route:POST /api/v1/companies/[companyId]/transactions/[id]/match-invoice")
V1_SUPPLIER_DOOR = pytest.mark.needs_stub("route:POST /api/v1/companies/[companyId]/transactions/[id]/match-supplier-invoice")

BANK_DATE = date(2026, 3, 10)
READING = {"documentKind": "receipt", "totals": {"total": 1500}, "invoice": {"currency": "SEK"}}
A_PERSON = CommitActor(type="user")
log = create_logger("underlag-on-booking-doors")


@dataclass(frozen=True, slots=True)
class Seed:
  user_id: UUID
  company_id: UUID
  fiscal_period_id: UUID
  customer: UUID
  supplier: UUID
  cash: UUID
  api_key: str


@dataclass(frozen=True, slots=True)
class Row:
  """A bank row with a document pinned to it and an inbox item matched to it."""

  tx: UUID
  pin: UUID
  matched_document: UUID
  item: UUID


@pytest.fixture(autouse=True)
def _unported_owners(monkeypatch: pytest.MonkeyPatch) -> None:
  """Stands in for the owners' functions that are still PortStubs, and for the PDF render, as the TS did."""
  install_invoicing_owner_fakes(monkeypatch)
  install_banking_owner_fakes(monkeypatch)
  install_purchasing_owner_fakes(monkeypatch)

  async def render(**_kw: Any) -> Any:
    return SimpleNamespace(buffer=b"%PDF-1.4 pg-real")

  monkeypatch.setattr(issue_and_book, "render_invoice_pdf_buffer", render)


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def account(session: AsyncSession, user_id: UUID, company_id: UUID, number: str, name: str, kind: str, normal: str) -> None:
  await run(
    session,
    """INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
       VALUES (:u, :c, :number, :name, :cls, :kind, :normal) ON CONFLICT DO NOTHING""",
    u=user_id,
    c=company_id,
    number=number,
    name=name,
    cls=int(number[0]),
    kind=kind,
    normal=normal,
  )


async def make_seed(session: AsyncSession, user: User) -> Seed:
  company_id = await insert_company(session, user.id)
  await insert_company_member(session, company_id, user.id)
  fiscal_period_id = await insert_fiscal_period(session, user.id, company_id)
  await set_active_company(session, user.id, company_id)
  ids = {"u": user.id, "c": company_id}
  await run(
    session,
    """INSERT INTO company_settings (user_id, company_id, entity_type, accounting_method, vat_registered, vat_number, company_name, org_number,
                                     bankgiro, address_line1, postal_code, city)
       VALUES (:u, :c, 'aktiebolag', 'accrual', true, 'SE556677889901', 'Konsultbolaget AB', '556677-8899', '5050-1055', 'Testgatan 1', '111 22',
               'Stockholm')""",
    **ids,
  )
  customer = await scalar(
    session,
    """INSERT INTO customers (user_id, company_id, name, customer_type, country, vat_number, org_number, address_line1, postal_code, city)
       VALUES (:u, :c, 'Kund AB', 'swedish_business', 'SE', 'SE559900123401', '559900-1234', 'Storgatan 1', '111 22', 'Stockholm') RETURNING id""",
    **ids,
  )
  supplier = await scalar(
    session,
    """INSERT INTO suppliers (user_id, company_id, name, supplier_type, default_currency)
       VALUES (:u, :c, 'Kontorsbolaget AB', 'swedish_business', 'SEK') RETURNING id""",
    **ids,
  )
  cash = await insert_cash_account(session, company_id, "1930", is_primary=True)
  for number, name, kind, normal in (
    ("1930", "Bank", "asset", "debit"),
    ("1510", "Kundfordringar", "asset", "debit"),
    ("2440", "Leverantörsskulder", "liability", "credit"),
    ("2611", "Utgående moms", "liability", "credit"),
    ("2641", "Ingående moms", "asset", "debit"),
    ("3001", "Försäljning", "revenue", "credit"),
    ("3740", "Öresavrundning", "revenue", "credit"),
    ("6110", "Kontorsmaterial", "expense", "debit"),
    ("6540", "IT-tjänster", "expense", "debit"),
  ):
    await account(session, user.id, company_id, number, name, kind, normal)
  key, key_hash, prefix = generate_api_key("live")
  await run(
    session,
    "INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, scopes) VALUES (:u, :c, :h, :p, 'Bokföringsnyckel', :scopes)",
    **ids,
    h=key_hash,
    p=prefix,
    scopes=["invoices:read", "invoices:write", "suppliers:read", "suppliers:write", "transactions:read", "transactions:write"],
  )
  return Seed(user.id, company_id, fiscal_period_id, customer, supplier, cash, key)


async def sent_invoice(client: httpx.AsyncClient, s: Seed) -> str:
  """A sent invoice of 1500 kr incl. moms, booked at issue."""
  created = await client.post(
    "/invoices",
    json={
      "customer_id": str(s.customer),
      "invoice_date": "2026-02-02",
      "due_date": "2026-03-31",
      "currency": "SEK",
      "items": [{"description": "Konsulttimmar", "quantity": 12, "unit": "tim", "unit_price": 100, "vat_rate": 25}],
    },
  )
  assert created.status_code == 200, created.text
  invoice_id = str(created.json()["data"]["id"])
  issued = await client.post(f"/invoices/{invoice_id}/mark-sent", json={})
  assert issued.status_code == 200, issued.text
  return invoice_id


async def registered_invoice(session: AsyncSession, s: Seed, number: str) -> str:
  """A registered supplier invoice of 1500 kr incl. moms, booked at registration."""
  payload = {
    "supplier_id": str(s.supplier),
    "supplier_invoice_number": number,
    "invoice_date": "2026-02-02",
    "due_date": "2026-03-31",
    "items": [{"description": "Pärmar", "amount": 1200, "account_number": "6110", "vat_rate": 0.25}],
  }
  result = await run_with_actor(A_PERSON, lambda: create_supplier_invoice(session, s.company_id, s.user_id, log, payload))
  assert result.ok and result.invoice is not None, result
  return str(result.invoice["id"])


async def document(session: AsyncSession, s: Seed, file_name: str) -> UUID:
  document_id = uuid4()
  await run(
    session,
    """INSERT INTO document_attachments (id, company_id, user_id, storage_path, file_name, sha256_hash, mime_type)
       VALUES (:id, :c, :u, :path, :name, :sha, 'application/pdf')""",
    id=document_id,
    c=s.company_id,
    u=s.user_id,
    path=f"documents/{s.company_id}/{document_id}/{file_name}",
    name=file_name,
    sha=f"sha-{document_id}",
  )
  return document_id


async def inbox_item(session: AsyncSession, s: Seed, document_id: UUID, matched_transaction_id: UUID | None = None) -> UUID:
  item_id = uuid4()
  await run(
    session,
    """INSERT INTO invoice_inbox_items (id, company_id, user_id, document_id, matched_transaction_id, extracted_data)
       VALUES (:id, :c, :u, :d, :tx, CAST(:reading AS jsonb))""",
    id=item_id,
    c=s.company_id,
    u=s.user_id,
    d=document_id,
    tx=matched_transaction_id,
    reading=json.dumps(READING),
  )
  return item_id


async def row_with_underlag(session: AsyncSession, s: Seed, amount: int) -> Row:
  pin = await document(session, s, "kvitto.pdf")
  matched_document = await document(session, s, "avi.pdf")
  tx = uuid4()
  await run(
    session,
    """INSERT INTO transactions (id, company_id, user_id, date, description, amount, currency, category, cash_account_id, document_id)
       VALUES (:id, :c, :u, :day, 'Rad', :amount, 'SEK', 'uncategorized', :cash, :pin)""",
    id=tx,
    c=s.company_id,
    u=s.user_id,
    day=BANK_DATE,
    amount=Decimal(amount),
    cash=s.cash,
    pin=pin,
  )
  return Row(tx, pin, matched_document, await inbox_item(session, s, matched_document, tx))


async def booked_entry(session: AsyncSession, tx: UUID) -> UUID:
  entry = await scalar(session, "SELECT journal_entry_id FROM transactions WHERE id = :id", id=tx)
  assert entry is not None, "the row is booked"
  return entry  # type: ignore[no-any-return]


async def on_verifikat(session: AsyncSession, document_id: UUID) -> UUID | None:
  return await scalar(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :id", id=document_id)  # type: ignore[no-any-return]


async def expect_underlag_landed(session: AsyncSession, row: Row) -> None:
  entry = await booked_entry(session, row.tx)
  assert await on_verifikat(session, row.pin) == entry, "the pinned document"
  assert await on_verifikat(session, row.matched_document) == entry, "the matched item's document"
  stamp = await scalar(session, "SELECT created_journal_entry_id FROM invoice_inbox_items WHERE id = :id", id=row.item)
  assert stamp == entry, "the matched item"


# ── The doors ──


async def match(client: httpx.AsyncClient, s: Seed, door: str, tx: UUID, kind: str, invoice_id: str) -> None:
  """POST match-invoice or match-supplier-invoice, at the session door or the v1 one."""
  path = f"/transactions/{tx}/match-{'invoice' if kind == 'customer' else 'supplier-invoice'}"
  body = {"invoice_id" if kind == "customer" else "supplier_invoice_id": invoice_id}
  if door == "v1":
    headers = {"Authorization": f"Bearer {s.api_key}", "Idempotency-Key": f"pg-underlag-{uuid4()}"}
    response = await client.post(f"/v1/companies/{s.company_id}{path}", json=body, headers=headers)
  else:
    response = await client.post(path, json=body)
  assert response.status_code == 200, response.text


async def customer_match(client: httpx.AsyncClient, session: AsyncSession, s: Seed, door: str = "session") -> Row:
  invoice_id = await sent_invoice(client, s)
  row = await row_with_underlag(session, s, 1500)
  await match(client, s, door, row.tx, "customer", invoice_id)
  return row


async def supplier_match(client: httpx.AsyncClient, session: AsyncSession, s: Seed, door: str = "session") -> Row:
  invoice_id = await registered_invoice(session, s, f"F-{door}")
  row = await row_with_underlag(session, s, -1500)
  await match(client, s, door, row.tx, "supplier", invoice_id)
  return row


async def batch_match(client: httpx.AsyncClient, session: AsyncSession, s: Seed) -> Row:
  invoices = [await sent_invoice(client, s), await sent_invoice(client, s)]
  row = await row_with_underlag(session, s, 3000)
  body = {"allocations": [{"kind": "customer_invoice", "invoice_id": i, "amount": 1500} for i in invoices]}
  outcome = await run_with_actor(A_PERSON, lambda: match_transaction_batch(session, s.company_id, s.user_id, structlog.get_logger(), str(row.tx), body))
  assert outcome.ok, outcome
  return row


async def expense_payout(client: httpx.AsyncClient, session: AsyncSession, s: Seed) -> Row:
  await account(session, s.user_id, s.company_id, "2893", "Skuld till ägare", "liability", "credit")
  await account(session, s.user_id, s.company_id, "5410", "Förbrukningsinventarier", "expense", "debit")
  row = await row_with_underlag(session, s, -1500)
  claim = uuid4()
  await run(
    session,
    """INSERT INTO expense_claims (id, company_id, user_id, claimant_name, description, expense_date, amount_sek, vat_sek, expense_account,
                                   liability_account, status)
       VALUES (:id, :c, :u, 'Anställd', 'Utlägg', '2026-03-01', 1500, 0, '5410', '2893', 'registered')""",
    id=claim,
    c=s.company_id,
    u=s.user_id,
  )
  response = await client.post(f"/transactions/{row.tx}/match-expense-payout", json={"claim_ids": [str(claim)]})
  assert response.status_code == 200, response.text
  return row


async def book_direct(_client: httpx.AsyncClient, session: AsyncSession, s: Seed) -> Row:
  """Another inbox item booked against the row: its own document follows it at either pin."""
  row = await row_with_underlag(session, s, -1500)
  own_document = await document(session, s, "faktura.pdf")
  own = await inbox_item(session, s, own_document)
  ctx, _, _ = make_ctx(session, s.company_id, s.user_id)
  body = {
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": BANK_DATE.isoformat(),
    "description": "Kvitto",
    "transaction_id": str(row.tx),
    "lines": [
      {"account_number": "6540", "debit_amount": 1200, "credit_amount": 0},
      {"account_number": "2641", "debit_amount": 300, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 1500},
    ],
  }
  request = make_request("POST", f"/items/{own}/book-direct", body, query={"_id": str(own)})
  response = await run_with_actor(A_PERSON, lambda: route("POST", "/items/:id/book-direct")(request, ctx))
  assert response.status_code == 200, body_of(response)
  assert await on_verifikat(session, own_document) == await booked_entry(session, row.tx), "the booked item's document"
  return row


class TestTheDoorsBookTheRow:
  """Fortknox's own: the doors of the expected failures below book the row as it is, at both pins."""

  @pytest.mark.parametrize("door", [batch_match, expense_payout])
  async def test_books_the_row(self, client: httpx.AsyncClient, session: AsyncSession, user: User, door: Any) -> None:
    row = await door(client, session, await make_seed(session, user))
    await booked_entry(session, row.tx)


class TestACustomerBankMatchCarriesTheRowsUnderlagOntoThePaymentVerifikat:
  @pytest.mark.parametrize("door", [pytest.param("session", marks=CUSTOMER_DOOR), pytest.param("v1", marks=V1_CUSTOMER_DOOR)])
  async def test_the_door(self, client: httpx.AsyncClient, session: AsyncSession, user: User, door: str) -> None:
    await expect_underlag_landed(session, await customer_match(client, session, await make_seed(session, user), door))

  @pytest.mark.needs_stub("api.agent.service.commit_pending_operation")
  async def test_the_approval_of_a_staged_match(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    s = await make_seed(session, user)
    invoice_id = await sent_invoice(client, s)
    row = await row_with_underlag(session, s, 1500)
    staged = await session.execute(
      text("""
        INSERT INTO pending_operations (user_id, company_id, operation_type, title, params)
        VALUES (:u, :c, 'match_transaction_invoice', 'match_transaction_invoice', CAST(:params AS jsonb)) RETURNING *
      """),
      {"u": s.user_id, "c": s.company_id, "params": json.dumps({"transaction_id": str(row.tx), "invoice_id": invoice_id})},
    )
    operation: Mapping[str, Any] = dict(staged.mappings().one())

    result = await run_with_actor(
      A_PERSON,
      lambda: commit_pending_operation(session, s.user_id, s.company_id, operation, commit_method="user_accept", actor={"type": "user"}),
    )

    assert result["status"] == "committed", result
    await expect_underlag_landed(session, row)

  @CUSTOMER_DOOR
  async def test_leaves_a_document_another_verifikat_holds_where_it_is_and_the_row_still_books(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    s = await make_seed(session, user)
    invoice_id = await sent_invoice(client, s)
    row = await row_with_underlag(session, s, 1500)
    other = await scalar(session, "SELECT journal_entry_id FROM invoices WHERE id = CAST(CAST(:id AS text) AS uuid)", id=invoice_id)
    await run(session, "UPDATE document_attachments SET journal_entry_id = :e WHERE id = :id", id=row.pin, e=other)

    await match(client, s, "session", row.tx, "customer", invoice_id)

    assert await on_verifikat(session, row.pin) == other
    assert await on_verifikat(session, row.matched_document) == await booked_entry(session, row.tx)


class TestABatchMatchCarriesTheRowsUnderlagOntoItsSamlingsverifikat:
  @BATCH
  async def test_one_row_two_invoices_one_verifikat(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await expect_underlag_landed(session, await batch_match(client, session, await make_seed(session, user)))


class TestASupplierBankMatchCarriesTheRowsUnderlagOntoThePaymentVerifikat:
  @pytest.mark.parametrize("door", [pytest.param("session", marks=SUPPLIER_DOOR), pytest.param("v1", marks=V1_SUPPLIER_DOOR)])
  async def test_the_door(self, client: httpx.AsyncClient, session: AsyncSession, user: User, door: str) -> None:
    await expect_underlag_landed(session, await supplier_match(client, session, await make_seed(session, user), door))

  @SUPPLIER_DOOR
  async def test_the_debit_of_a_signed_payment_order(self, session: AsyncSession, user: User) -> None:
    s = await make_seed(session, user)
    invoice_id = await registered_invoice(session, s, "F-order")
    row = await row_with_underlag(session, s, -1500)
    invoice = (
      (
        await session.execute(
          text("""
            SELECT si.*, to_jsonb(s) AS supplier,
                   (SELECT jsonb_agg(to_jsonb(i)) FROM supplier_invoice_items i WHERE i.supplier_invoice_id = si.id) AS items
              FROM supplier_invoices si JOIN suppliers s ON s.id = si.supplier_id WHERE si.id = CAST(:id AS uuid)
          """),
          {"id": invoice_id},
        )
      )
      .mappings()
      .one()
    )
    transaction = (await session.execute(text("SELECT * FROM transactions WHERE id = :id"), {"id": row.tx})).mappings().one()
    args = {
      "transaction": dict(transaction),
      "invoice": dict(invoice),
      "userId": s.user_id,
      "companyId": s.company_id,
      "log": log,
      "match": {"action": "auto_matched", "method": "payment_order", "confidence": 1},
      "linkBasis": {"basis": "rule_ocr_reference", "evidence": {"rule_id": "payment_order:end_to_end_id", "score": 1}},
    }

    outcome = await run_with_actor(A_PERSON, lambda: book_supplier_bank_match(session, args))

    assert outcome["ok"] is True, outcome
    await expect_underlag_landed(session, row)

  async def test_leaves_a_superseded_version_of_the_pinned_document_off_the_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    s = await make_seed(session, user)
    invoice_id = await registered_invoice(session, s, "F-version")
    row = await row_with_underlag(session, s, -1500)
    await run(session, "UPDATE document_attachments SET is_current_version = false WHERE id = :id", id=row.pin)

    await match(client, s, "session", row.tx, "supplier", invoice_id)

    assert await on_verifikat(session, row.pin) is None


class TestAnExpensePayoutMatchedToABankRowCarriesTheRowsUnderlagOntoItsVerifikat:
  @EXPENSE_PAYOUT
  async def test_one_row_one_registered_claim(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await expect_underlag_landed(session, await expense_payout(client, session, await make_seed(session, user)))


class TestBookingAnInboxItemAgainstABankRowCarriesTheRowsOwnPinToo:
  @BOOK_DIRECT
  async def test_book_direct(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await expect_underlag_landed(session, await book_direct(client, session, await make_seed(session, user)))
