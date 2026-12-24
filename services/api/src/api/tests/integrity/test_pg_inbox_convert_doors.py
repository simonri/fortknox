"""Port of tests/pg/inbox-convert-doors.pg.test.ts: one inbox item through every door that turns it into a supplier
invoice, on real Postgres: the dashboard route (the invoice-inbox extension's POST /items/:id/convert), the v1 route on
a real API key and the approval of a staged conversion (gnubok_create_supplier_invoice_from_inbox). They all run
convertInboxItemToSupplierInvoice, so the item decides the answer and the door does not: the same notes, the same
events, the same refusals.

The session door runs the ported extension route against the test session, with the TS's mocks as they were: no
storage (the document already exists), the events recorded off the bus. The session door runs the
b0b481b9d conversion (api.documents.inbox_convert) until agent's src/lib/operations/inbox-convert.ts (agent.api.20)
lands with the INBOX_ITEM_ALREADY_BOOKED and pair guards, so the refusal cases wait for that.
The v1 route
(/api/v1/companies/{companyId}/inbox-items/{id}/convert, public_api) is not ported yet: its cases are written against
the route through the `client` fixture and wait for it (needs_stub on the route row). The staged door waits for mcp's
tool registry and agent's commitPendingOperation (needs_stub on api.mcp.service.execute_gnubok_tool, with
api.agent.service.commit_pending_operation). The PostgREST shim the TS ran through has no counterpart: the services
take the session.
"""

import dataclasses
import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
import pytest
from api.agent.service import commit_pending_operation
from api.api_keys.service import generate_api_key
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.events import bus
from api.mcp.service import execute_gnubok_tool
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, scalar, seed_company
from api.tests.purchasing.inbox_harness import body_of, make_ctx, make_request, route
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

Door = Literal["session", "v1", "staged"]
V1_ROUTE = "route:POST /api/v1/companies/[companyId]/inbox-items/[id]/convert"
STAGED_TOOL = "api.mcp.service.execute_gnubok_tool"
BOOKED_GUARDS = "src/lib/operations/inbox-convert.ts (agent.api.20)"


def doors(session_needs: str | None = None) -> list[Any]:
  """DOORS for it.each, each waiting for what it runs through."""
  return [
    pytest.param("session", id="session", marks=[pytest.mark.needs_stub(session_needs)] if session_needs else []),
    pytest.param("v1", id="v1", marks=pytest.mark.needs_stub(V1_ROUTE)),
    pytest.param("staged", id="staged", marks=pytest.mark.needs_stub(STAGED_TOOL)),
  ]


@dataclass(frozen=True, slots=True)
class Seed:
  user_id: UUID
  company_id: UUID
  fiscal_period_id: UUID
  supplier: UUID
  api_key: str


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def seed(session: AsyncSession, accounting_method: Literal["accrual", "cash"] = "accrual") -> Seed:
  s = await seed_company(session)
  await run(
    session,
    """INSERT INTO company_settings (user_id, company_id, entity_type, accounting_method, vat_registered, company_name, org_number)
       VALUES (:u, :c, 'aktiebolag', :method, true, 'Konsultbolaget AB', '556677-8899')""",
    u=s.user_id,
    c=s.company_id,
    method=accounting_method,
  )
  supplier = await scalar(
    session,
    """INSERT INTO suppliers (user_id, company_id, name, org_number, supplier_type, default_currency, default_expense_account)
       VALUES (:u, :c, 'Lunchkrogen AB', '559900-1234', 'swedish_business', 'SEK', '6071') RETURNING id""",
    u=s.user_id,
    c=s.company_id,
  )
  for number, name, cls, kind, normal in (
    ("1930", "Bank", 1, "asset", "debit"),
    ("2440", "Leverantörsskulder", 2, "liability", "credit"),
    ("2641", "Ingående moms", 2, "asset", "debit"),
    ("6071", "Representation", 6, "expense", "debit"),
  ):
    await run(
      session,
      """INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
         VALUES (:u, :c, :n, :name, :cls, :kind, :normal) ON CONFLICT DO NOTHING""",
      u=s.user_id,
      c=s.company_id,
      n=number,
      name=name,
      cls=cls,
      kind=kind,
      normal=normal,
    )
  key, key_hash, prefix = generate_api_key("live")
  await run(
    session,
    "INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, scopes) VALUES (:u, :c, :h, :p, 'Bokföringsnyckel', :scopes)",
    u=s.user_id,
    c=s.company_id,
    h=key_hash,
    p=prefix,
    scopes=["suppliers:read", "suppliers:write", "documents:read", "documents:write"],
  )
  return Seed(s.user_id, s.company_id, s.fiscal_period_id, supplier, key)


NUMBER = "F-1001"
READING: dict[str, Any] = {
  "documentKind": "supplier_invoice",
  "supplier": {"name": "Lunchkrogen AB", "orgNumber": "559900-1234"},
  "invoice": {"invoiceNumber": NUMBER, "invoiceDate": "2026-03-02", "dueDate": "2026-04-01", "currency": "SEK"},
  "totals": {"subtotal": 1000, "vatAmount": 250, "total": 1250},
  "lineItems": [{"description": "Kundlunch", "quantity": 1, "unitPrice": 1000, "lineTotal": 1000, "vatRate": 25, "accountSuggestion": "6071"}],
}
CHANNEL_CONTEXT: dict[str, Any] = {
  "channel": "whatsapp",
  "representation": {"purpose": "Kundmöte", "participants": [{"name": "Anna Berg", "company": "Bolag AB"}]},
  "user_note": "Lunch efter mötet",
}
NOTES = "Representation: Anna Berg (Bolag AB) · Syfte: Kundmöte · Lunch efter mötet"


async def document(session: AsyncSession, s: Seed, journal_entry_id: UUID | None = None) -> UUID:
  document_id = uuid4()
  await run(
    session,
    """INSERT INTO document_attachments (id, company_id, user_id, storage_path, file_name, sha256_hash, mime_type, journal_entry_id)
       VALUES (:id, :c, :u, :path, 'faktura.pdf', :sha, 'application/pdf', :je)""",
    id=document_id,
    c=s.company_id,
    u=s.user_id,
    path=f"{s.company_id}/{document_id}.pdf",
    sha=f"sha-{document_id}",
    je=journal_entry_id,
  )
  return document_id


async def inbox_item(
  session: AsyncSession,
  s: Seed,
  document_id: UUID,
  *,
  channel_context: Any = None,
  resend_email_id: str | None = None,
  stamped_on: UUID | None = None,
  reading: Any = None,
) -> UUID:
  item_id = uuid4()
  await run(
    session,
    """INSERT INTO invoice_inbox_items (id, company_id, user_id, document_id, status, source, extracted_data, matched_supplier_id,
                                        channel_context, resend_email_id, created_journal_entry_id)
       VALUES (:id, :c, :u, :doc, 'received', 'email', CAST(:reading AS jsonb), :supplier, CAST(:channel AS jsonb), :mail, :stamp)""",
    id=item_id,
    c=s.company_id,
    u=s.user_id,
    doc=document_id,
    reading=json.dumps(reading if reading is not None else READING),
    supplier=s.supplier,
    channel=json.dumps(channel_context),
    mail=resend_email_id,
    stamp=stamped_on,
  )
  return item_id


async def posted_entry(session: AsyncSession, s: Seed) -> UUID:
  return await insert_posted_journal_entry(
    session,
    seed_of(s),
    voucher_number=1,
    entry_date=date(2026, 3, 2),
    description="Bokad för hand",
    lines=(Line("6071", 1250, 0), Line("1930", 0, 1250)),
  )


def seed_of(s: Seed) -> Seeded:
  return Seeded(s.user_id, s.company_id, s.fiscal_period_id)


def body(s: Seed) -> dict[str, Any]:
  return {
    "supplier_id": str(s.supplier),
    "supplier_invoice_number": NUMBER,
    "invoice_date": "2026-03-02",
    "due_date": "2026-04-01",
    "items": [{"description": "Kundlunch", "amount": 1000, "account_number": "6071", "vat_rate": 0.25}],
  }


@dataclass(slots=True)
class Answer:
  ok: bool
  code: str | None
  body: Any


class Emitted:
  """The bus subscription the TS kept: the supplier invoice events the conversion emitted, in order (the engine's own
  journal_entry events pass unrecorded)."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.types: list[str] = []

    async def emit(event: Any, **_kw: Any) -> None:
      name = event["type"] if isinstance(event, dict) else event.type
      if name.startswith("supplier_invoice."):
        self.types.append(name)

    monkeypatch.setattr(bus.event_bus, "emit", emit)


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> Emitted:
  return Emitted(monkeypatch)


async def approve(session: AsyncSession, s: Seed, operation_id: str) -> Answer:
  operation = (await session.execute(text("SELECT * FROM pending_operations WHERE id = :id"), {"id": operation_id})).mappings().one()
  result = await run_with_actor(
    CommitActor("user"),
    lambda: commit_pending_operation(session, s.user_id, s.company_id, dict(operation), commit_method="user_accept", actor={"type": "user"}),
  )
  return Answer(result.get("status") == "committed", result.get("code"), result)


async def stage(session: AsyncSession, s: Seed, item: UUID) -> dict[str, Any]:
  return await execute_gnubok_tool(
    session,
    "gnubok_create_supplier_invoice_from_inbox",
    {"inbox_item_id": str(item), "__keyScopes": []},
    str(s.company_id),
    str(s.user_id),
    {"type": "api_key"},
  )


_idempotency = 0


async def convert(session: AsyncSession, client: httpx.AsyncClient, s: Seed, door: Door, item: UUID, emitted: Emitted) -> Answer:
  """One conversion through one door: did it register, and the refusal's code when not."""
  global _idempotency
  if door == "staged":
    try:
      staged = await stage(session, s, item)
    except Exception as err:
      return Answer(False, getattr(err, "code", None), str(err))
    return await approve(session, s, staged["operation_id"])
  if door == "session":
    ctx, _, recorded = make_ctx(session, s.company_id, s.user_id)

    async def emit(event: Any) -> None:
      await recorded(event)
      await bus.event_bus.emit(event, session=session)

    response = await run_with_actor(
      CommitActor("user"),
      lambda: route("POST", "/items/:id/convert")(make_request("POST", f"/items/{item}/convert", body(s), query={"_id": str(item)}), replace_emit(ctx, emit)),
    )
    parsed = body_of(response)
    status = response.status_code
  else:
    _idempotency += 1
    reply = await client.post(
      f"/v1/companies/{s.company_id}/inbox-items/{item}/convert",
      json=body(s),
      headers={"Authorization": f"Bearer {s.api_key}", "Idempotency-Key": f"pg-convert-{_idempotency}"},
    )
    parsed, status = reply.json(), reply.status_code
  error = parsed.get("error") if isinstance(parsed, dict) else None
  return Answer(200 <= status < 300, error.get("code") if isinstance(error, dict) else None, parsed)


def replace_emit(ctx: Any, emit: Any) -> Any:
  return dataclasses.replace(ctx, emit=emit)


async def invoices_of(session: AsyncSession, s: Seed) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT id::text, notes, total::text, subtotal::text, vat_amount::text, document_id::text, registration_journal_entry_id::text
        FROM supplier_invoices WHERE company_id = :c
    """),
    {"c": s.company_id},
  )
  return [dict(r) for r in rows.mappings()]


async def document_on(session: AsyncSession, document_id: UUID) -> str | None:
  value = await scalar(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :id", id=document_id)
  return str(value) if value is not None else None


class TestEveryDoorRegistersTheSameInvoice:
  @pytest.mark.parametrize("door", doors())
  async def test_the_chat_context_lands_in_the_notes_both_events_fire_the_document_holds_the_verifikat(
    self, session: AsyncSession, client: httpx.AsyncClient, emitted: Emitted, door: Door
  ) -> None:
    s = await seed(session)
    document_id = await document(session, s)
    item = await inbox_item(session, s, document_id, channel_context=CHANNEL_CONTEXT)

    answer = await convert(session, client, s, door, item, emitted)

    assert answer.ok, answer.body
    [invoice] = await invoices_of(session, s)
    assert (invoice["notes"], invoice["document_id"]) == (NOTES, str(document_id))
    assert [Decimal(invoice[k]) for k in ("total", "subtotal", "vat_amount")] == [1250, 1000, 250]
    assert emitted.types == ["supplier_invoice.registered", "supplier_invoice.confirmed"]
    assert await document_on(session, document_id) == invoice["registration_journal_entry_id"]
    stamped = await scalar(session, "SELECT created_supplier_invoice_id::text FROM invoice_inbox_items WHERE id = :id", id=item)
    assert stamped == invoice["id"]


class TestAnItemSomethingBooksAlready:
  @pytest.mark.parametrize("door", doors(BOOKED_GUARDS))
  async def test_refuses_a_registration_verifikat_next_to_the_live_verifikat_its_document_sits_on_and_posts_nothing(
    self, session: AsyncSession, client: httpx.AsyncClient, emitted: Emitted, door: Door
  ) -> None:
    s = await seed(session)
    entry = await posted_entry(session, s)
    item = await inbox_item(session, s, await document(session, s, entry))

    answer = await convert(session, client, s, door, item, emitted)

    assert (answer.ok, answer.code) == (False, "INBOX_ITEM_ALREADY_BOOKED")
    assert await invoices_of(session, s) == []

  @pytest.mark.parametrize("door", doors(BOOKED_GUARDS))
  async def test_refuses_a_registration_verifikat_on_an_item_stamped_on_a_live_verifikat(
    self, session: AsyncSession, client: httpx.AsyncClient, emitted: Emitted, door: Door
  ) -> None:
    s = await seed(session)
    entry = await posted_entry(session, s)
    item = await inbox_item(session, s, await document(session, s), stamped_on=entry)

    answer = await convert(session, client, s, door, item, emitted)

    assert (answer.ok, answer.code) == (False, "INBOX_ITEM_ALREADY_BOOKED")
    assert await invoices_of(session, s) == []

  @pytest.mark.needs_stub(STAGED_TOOL)
  async def test_an_approval_refuses_what_got_booked_after_it_was_staged_and_posts_nothing(self, session: AsyncSession) -> None:
    s = await seed(session)
    document_id = await document(session, s)
    item = await inbox_item(session, s, document_id)
    staged = await stage(session, s, item)
    entry = await posted_entry(session, s)
    await run(session, "UPDATE document_attachments SET journal_entry_id = :e WHERE id = :id", e=entry, id=document_id)

    answer = await approve(session, s, staged["operation_id"])

    assert (answer.ok, answer.code) == (False, "INBOX_ITEM_ALREADY_BOOKED")
    assert await invoices_of(session, s) == []

  @pytest.mark.parametrize("door", doors())
  async def test_converts_when_the_verifikat_that_held_the_document_is_reversed(
    self, session: AsyncSession, client: httpx.AsyncClient, emitted: Emitted, door: Door
  ) -> None:
    # Nothing books the purchase any more.
    s = await seed(session)
    entry = await posted_entry(session, s)
    document_id = await document(session, s, entry)
    item = await inbox_item(session, s, document_id)
    await run(session, "UPDATE journal_entries SET status = 'reversed' WHERE id = :id", id=entry)

    answer = await convert(session, client, s, door, item, emitted)

    assert answer.ok, answer.body
    # The link is permanent: the document stays where it was.
    assert await document_on(session, document_id) == str(entry)

  @pytest.mark.parametrize("door", doors())
  async def test_registers_with_no_verifikat_under_kontantmetoden_the_conversion_itself_posts_nothing(
    self, session: AsyncSession, client: httpx.AsyncClient, emitted: Emitted, door: Door
  ) -> None:
    s = await seed(session, "cash")
    entry = await posted_entry(session, s)
    document_id = await document(session, s, entry)
    item = await inbox_item(session, s, document_id)

    answer = await convert(session, client, s, door, item, emitted)

    assert answer.ok, answer.body
    [invoice] = await invoices_of(session, s)
    assert (invoice["registration_journal_entry_id"], invoice["document_id"]) == (None, str(document_id))
    assert await document_on(session, document_id) == str(entry)


RECEIPT: dict[str, Any] = {**READING, "documentKind": "receipt", "invoice": {**READING["invoice"], "invoiceNumber": None, "dueDate": None}}


class TestTheOtherHalfOfThePurchase:
  @pytest.mark.parametrize("door", doors(BOOKED_GUARDS))
  async def test_refuses_an_invoice_whose_receipt_in_the_same_mail_is_booked(
    self, session: AsyncSession, client: httpx.AsyncClient, emitted: Emitted, door: Door
  ) -> None:
    s = await seed(session)
    entry = await posted_entry(session, s)
    await inbox_item(session, s, await document(session, s, entry), resend_email_id="mail-1", stamped_on=entry, reading=RECEIPT)
    item = await inbox_item(session, s, await document(session, s), resend_email_id="mail-1")

    answer = await convert(session, client, s, door, item, emitted)

    assert answer.ok is False
    assert await invoices_of(session, s) == []
