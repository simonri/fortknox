"""Ports of src/lib/invoices/__tests__/invoice-underlag.test.ts (15) and
src/app/api/invoices/[id]/underlag/__tests__/route.test.ts (13), over real rows. The two 'table is not deployed yet' cases
rename the table for the case (DDL is transactional)."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.invoices import invoice_underlag
from api.invoices.invoice_underlag import MAX_UNDERLAG_PER_INVOICE, attach_invoice_underlag, detach_invoice_underlag, list_invoice_underlag
from api.models.user import User
from api.tests.documents.invoice_link_rows import document_exists
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, insert_posted_journal_entry, scalar
from api.tests.invoicing.conftest import insert_invoice, set_role
from api.tests.invoicing.invoice_file_rows import insert_file, link, linked
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TABLE = "invoice_underlag"


async def sent(session: AsyncSession, company: UUID, user: User) -> UUID:
  return await insert_invoice(session, company, user.id, status="sent", invoice_number="1042")


async def linked_invoice(session: AsyncSession, company: UUID, user: User, name: str = "a.pdf") -> tuple[UUID, UUID]:
  invoice, document = await sent(session, company, user), await insert_file(session, company, user.id, name)
  await link(session, TABLE, company, invoice, document)
  return invoice, document


async def drop_table(session: AsyncSession) -> None:
  await session.execute(text("ALTER TABLE invoice_underlag RENAME TO invoice_underlag_gone"))


def after_read(monkeypatch: pytest.MonkeyPatch, act: Any) -> None:
  """Runs `act` right after the service's first read of the links: a concurrent call that lands in between."""
  read, done = invoice_underlag._read_underlag, []

  async def spy(*args: Any) -> Any:
    rows = await read(*args)
    if not done:
      done.append(True)
      await act()
    return rows

  monkeypatch.setattr(invoice_underlag, "_read_underlag", spy)


class TestListInvoiceUnderlag:
  async def test_answers_404_for_an_invoice_outside_the_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    quote = await insert_invoice(session, company, user.id, document_type="quote")
    # A quote, proforma or delivery note is not an invoice the underlag can rest on.
    for invoice in (await sent(session, other, user), quote, uuid4()):
      outcome = await list_invoice_underlag(session, company, str(invoice))
      assert (outcome.ok, outcome.code) == (False, "INVOICE_NOT_FOUND")

  async def test_lists_each_document_with_its_own_verifikat_never_changed_by_the_link(self, session: AsyncSession, company: UUID, user: User) -> None:
    period = await insert_fiscal_period(session, user.id, company)
    entry = await insert_posted_journal_entry(session, Seeded(user.id, company, period), entry_date=date(2026, 6, 1), voucher_series="B", voucher_number=14)
    invoice = await sent(session, company, user)
    booked = await insert_file(session, company, user.id, "dahl-88412.pdf", size=2048, journal_entry_id=entry)
    loose = await insert_file(session, company, user.id, "tidrapport.pdf")
    for document in (booked, loose):
      await link(session, TABLE, company, invoice, document)

    outcome = await list_invoice_underlag(session, company, str(invoice))

    assert outcome.ok
    assert outcome.data["invoice_id"] == str(invoice)
    first, second = outcome.data["underlag"]
    assert isinstance(first.pop("document_created_at"), str)
    assert isinstance(first.pop("attached_at"), str)
    assert first == {
      "document_id": str(booked),
      "file_name": "dahl-88412.pdf",
      "mime_type": "application/pdf",
      "file_size_bytes": 2048,
      "journal_entry_id": str(entry),
      "voucher": "B14",
    }
    assert (second["document_id"], second["journal_entry_id"], second["voucher"]) == (str(loose), None, None)

  async def test_answers_an_empty_list_while_the_table_is_not_deployed_yet(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, _ = await linked_invoice(session, company, user)
    await drop_table(session)
    outcome = await list_invoice_underlag(session, company, str(invoice))
    assert (outcome.ok, outcome.data) == (True, {"invoice_id": str(invoice), "underlag": []})


class TestAttachInvoiceUnderlag:
  async def test_answers_404_for_an_invoice_outside_the_company_and_writes_nothing(self, session: AsyncSession, company: UUID, user: User) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    foreign = await sent(session, other, user)
    outcome = await attach_invoice_underlag(session, company, str(foreign), [str(await insert_file(session, company, user.id))], dry_run=False)
    assert (outcome.ok, outcome.code) == (False, "INVOICE_NOT_FOUND")
    assert await linked(session, TABLE, foreign) == []

  async def test_answers_a_document_of_another_company_like_a_missing_one_and_links_none_of_the_set(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    invoice = await sent(session, company, user)
    own, foreign = await insert_file(session, company, user.id), await insert_file(session, other, user.id)
    outcome = await attach_invoice_underlag(session, company, str(invoice), [str(own), str(foreign)], dry_run=False)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "INVOICE_ATTACHMENT_DOCUMENT_NOT_FOUND", {"document_ids": [str(foreign)]})
    assert await linked(session, TABLE, invoice) == []

  async def test_refuses_a_superseded_version(self, session: AsyncSession, company: UUID, user: User) -> None:
    old = await insert_file(session, company, user.id, current=False)
    outcome = await attach_invoice_underlag(session, company, str(await sent(session, company, user)), [str(old)], dry_run=False)
    assert (outcome.ok, outcome.code) == (False, "INVOICE_ATTACHMENT_DOCUMENT_NOT_FOUND")

  async def test_holds_an_invoice_to_the_per_invoice_ceiling(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await sent(session, company, user)
    for i in range(MAX_UNDERLAG_PER_INVOICE):
      await link(session, TABLE, company, invoice, await insert_file(session, company, user.id, f"{i}.pdf"))
    extra = await insert_file(session, company, user.id)
    outcome = await attach_invoice_underlag(session, company, str(invoice), [str(extra)], dry_run=False)
    assert (outcome.ok, outcome.code) == (False, "INVOICE_UNDERLAG_TOO_MANY")
    assert len(await linked(session, TABLE, invoice)) == MAX_UNDERLAG_PER_INVOICE

  async def test_a_dry_run_says_what_would_be_linked_and_writes_nothing(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, a = await linked_invoice(session, company, user)
    b = await insert_file(session, company, user.id, "dahl.pdf")
    outcome = await attach_invoice_underlag(session, company, str(invoice), [str(a), str(b)], dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview == {
      "invoice_id": str(invoice),
      "invoice_number": "1042",
      "attach": [{"document_id": str(b), "file_name": "dahl.pdf"}],
      "already_attached_document_ids": [str(a)],
      "underlag_count_after": 2,
    }
    assert await linked(session, TABLE, invoice) == [a]

  async def test_links_new_documents_in_the_order_given_and_leaves_linked_ones_alone(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, a = await linked_invoice(session, company, user)
    b, c = [await insert_file(session, company, user.id, f"{n}.pdf") for n in "bc"]
    outcome = await attach_invoice_underlag(session, company, str(invoice), [str(a), str(c), str(b), str(b)], dry_run=False)
    assert outcome.ok
    assert outcome.data["attached_document_ids"] == [str(c), str(b)]
    assert await linked(session, TABLE, invoice) == [a, c, b]
    # The document's own row is only read: its verifikat link is never written.
    assert await scalar(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :d", d=b) is None

  async def test_treats_a_concurrent_link_of_the_same_document_as_done(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    invoice, document = await sent(session, company, user), await insert_file(session, company, user.id)
    after_read(monkeypatch, lambda: link(session, TABLE, company, invoice, document))
    outcome = await attach_invoice_underlag(session, company, str(invoice), [str(document)], dry_run=False)
    assert outcome.ok
    assert [u["document_id"] for u in outcome.data["underlag"]] == [str(document)]

  async def test_answers_a_retryable_refusal_while_the_table_is_not_deployed_yet(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, document = await sent(session, company, user), await insert_file(session, company, user.id)
    await drop_table(session)
    outcome = await attach_invoice_underlag(session, company, str(invoice), [str(document)], dry_run=False)
    assert (outcome.ok, outcome.code) == (False, "INVOICE_UNDERLAG_UNAVAILABLE")


class TestDetachInvoiceUnderlag:
  async def test_answers_404_for_a_document_the_invoice_does_not_rest_on(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, a = await linked_invoice(session, company, user)
    other = str(uuid4())
    outcome = await detach_invoice_underlag(session, company, str(invoice), other, dry_run=False)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "INVOICE_UNDERLAG_NOT_FOUND", {"document_id": other})
    assert await linked(session, TABLE, invoice) == [a]

  async def test_a_dry_run_names_the_file_and_writes_nothing(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, a = await linked_invoice(session, company, user)
    outcome = await detach_invoice_underlag(session, company, str(invoice), str(a), dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview == {"invoice_id": str(invoice), "invoice_number": "1042", "document_id": str(a), "file_name": "a.pdf"}
    assert await linked(session, TABLE, invoice) == [a]

  async def test_removes_only_the_link_of_this_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, a = await linked_invoice(session, company, user)
    other_invoice = await insert_invoice(session, company, user.id, status="sent", invoice_number="1043")
    await link(session, TABLE, company, other_invoice, a)
    outcome = await detach_invoice_underlag(session, company, str(invoice), str(a), dry_run=False)
    assert (outcome.ok, outcome.data) == (True, {"invoice_id": str(invoice), "document_id": str(a), "detached": True})
    assert await linked(session, TABLE, invoice) == []
    assert await linked(session, TABLE, other_invoice) == [a]
    assert await document_exists(session, a)

  async def test_answers_404_when_a_concurrent_call_removed_it_first(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    invoice, a = await linked_invoice(session, company, user)
    after_read(monkeypatch, lambda: session.execute(text("DELETE FROM invoice_underlag WHERE invoice_id = :i"), {"i": invoice}))
    outcome = await detach_invoice_underlag(session, company, str(invoice), str(a), dry_run=False)
    assert (outcome.ok, outcome.code) == (False, "INVOICE_UNDERLAG_NOT_FOUND")


class TestUnderlagRoute:
  async def test_get_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", f"/invoices/{uuid4()}/underlag")).status_code == 401

  async def test_get_returns_404_for_a_malformed_invoice_id(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/invoices/nope/underlag")).status_code == 404

  async def test_get_returns_404_for_an_invoice_outside_the_active_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    invoice, _ = await linked_invoice(session, other, user)
    res = await client.get(f"/invoices/{invoice}/underlag")
    assert (res.status_code, res.json()["error"]["code"]) == (404, "INVOICE_NOT_FOUND")

  async def test_get_lists_the_underlag_of_the_active_company(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, document = await linked_invoice(session, company, user, "dahl-88412.pdf")
    res = await client.get(f"/invoices/{invoice}/underlag")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["invoice_id"] == str(invoice)
    assert [(u["document_id"], u["file_name"]) for u in data["underlag"]] == [(str(document), "dahl-88412.pdf")]

  async def test_post_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await sent(session, company, user)
    assert (await anonymous(app, "POST", f"/invoices/{invoice}/underlag")).status_code == 401

  async def test_post_refuses_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, document = await sent(session, company, user), await insert_file(session, company, user.id)
    await set_role(session, company, user.id, "viewer")
    assert (await client.post(f"/invoices/{invoice}/underlag", json={"document_ids": [str(document)]})).status_code == 403
    assert await linked(session, TABLE, invoice) == []

  @pytest.mark.parametrize("body", [{"document_ids": []}, {"document_ids": ["nope"]}, {}, {"document_ids": [str(UUID(int=i)) for i in range(26)]}])
  async def test_post_returns_400_for_an_empty_malformed_or_too_long_document_list(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, body: dict[str, Any]
  ) -> None:
    assert (await client.post(f"/invoices/{await sent(session, company, user)}/underlag", json=body)).status_code == 400

  async def test_post_returns_the_service_refusal_for_a_document_outside_the_archive(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    missing = str(uuid4())
    res = await client.post(f"/invoices/{await sent(session, company, user)}/underlag", json={"document_ids": [missing]})
    assert res.status_code == 404
    assert res.json()["error"]["details"] == {"document_ids": [missing]}

  async def test_post_links_the_documents_and_answers_the_list(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, document = await sent(session, company, user), await insert_file(session, company, user.id)
    res = await client.post(f"/invoices/{invoice}/underlag", json={"document_ids": [str(document)]})
    assert res.status_code == 200
    assert res.json()["data"]["attached_document_ids"] == [str(document)]
    assert [u["document_id"] for u in res.json()["data"]["underlag"]] == [str(document)]

  async def test_delete_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, document = await linked_invoice(session, company, user)
    assert (await anonymous(app, "DELETE", f"/invoices/{invoice}/underlag/{document}")).status_code == 401
    assert await linked(session, TABLE, invoice) == [document]

  async def test_delete_returns_404_for_a_document_the_invoice_does_not_rest_on(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    res = await client.delete(f"/invoices/{await sent(session, company, user)}/underlag/{uuid4()}")
    assert (res.status_code, res.json()["error"]["code"]) == (404, "INVOICE_UNDERLAG_NOT_FOUND")

  async def test_delete_returns_404_for_a_malformed_document_id(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    res = await client.delete(f"/invoices/{await sent(session, company, user)}/underlag/nope")
    assert (res.status_code, res.json()["error"]["code"]) == (404, "INVOICE_UNDERLAG_NOT_FOUND")

  async def test_delete_removes_the_link(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, document = await linked_invoice(session, company, user)
    res = await client.delete(f"/invoices/{invoice}/underlag/{document}")
    assert (res.status_code, res.json()) == (200, {"data": {"invoice_id": str(invoice), "document_id": str(document), "detached": True}})
    assert await linked(session, TABLE, invoice) == []
