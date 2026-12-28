"""Port of src/app/api/invoices/[id]/mark-sent/__tests__/route.test.ts (29, each it.each counted once): POST
/invoices/{id}/mark-sent.

The TS mocked the number allocation, react-pdf, the journal generator, the accrual schedules, issueCreditNote,
uploadDocument and the manual delivery. Here they run for real against the database (the F-number, the verifikat
through the engine, the archived document, the delivery row) with the template as `render_spy`; a case that needs a
failure injects it at the seam the TS's mock stood for (the generator, the upload, a concurrent status flip). The
kontantfaktura is settled by the real settle_invoice_payment.
"""

import json
from datetime import date
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping.service import AccountsNotInChartError
from api.invoices import issue_and_book, settle_invoice_payment
from api.models.user import User
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.invoicing.conftest import RenderSpy, insert_customer, insert_draft_entry, insert_invoice, upsert_settings
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE_ID = UUID("51111111-1111-4111-8111-111111111111")
CREDIT_ID = UUID("53333333-3333-4333-8333-333333333333")


@pytest.fixture(autouse=True)
def _pdf_bytes(render_spy: RenderSpy) -> None:
  """The archive's magic-byte check reads a PDF header (the TS mocked uploadDocument, so its bytes were never read)."""
  render_spy.buffer = b"%PDF-1.4\n%fake-pdf\n"


def url(invoice_id: UUID) -> str:
  return f"/invoices/{invoice_id}/mark-sent"


async def seed(session: AsyncSession, company: UUID, user: User, *, settings: dict[str, Any] | None = None, period: bool = True, **invoice: Any) -> UUID:
  """makeCompanySettings({accounting_method: 'accrual', entity_type: 'enskild_firma', bankgiro: '123-4567'}),
  makeCustomer({email: 'kund@test.se'}) and the draft F-2026010 with its Consulting row (2024-06-15)."""
  await upsert_settings(
    session,
    company,
    user.id,
    **{
      "company_name": "Test Firma",
      "accounting_method": "accrual",
      "entity_type": "enskild_firma",
      "bankgiro": "123-4567",
      "vat_registered": True,
      "vat_number": "SE556012579001",
      **(settings or {}),
    },
  )
  if period:
    await insert_fiscal_period(session, user.id, company, period_start=date(2024, 1, 1), period_end=date(2024, 12, 31), name="2024")
  customer = await insert_customer(session, company, user.id, "Test AB", email="kund@test.se")
  invoice_id = invoice.pop("id", INVOICE_ID)
  await insert_invoice(
    session,
    company,
    user.id,
    id=invoice_id,
    customer_id=customer,
    **{"status": "draft", "invoice_number": "F-2026010", "invoice_date": date(2024, 6, 15), "due_date": date(2024, 7, 15), **invoice},
  )
  await session.execute(
    text("""
      INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount)
      VALUES (:i, 0, 'Consulting', 10, 'tim', 1000, 10000, 25, 2500)
    """),
    {"i": invoice_id},
  )
  return customer


async def row(session: AsyncSession, invoice_id: UUID = INVOICE_ID) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM invoices WHERE id = :i"), {"i": invoice_id})).mappings().one())


async def documents(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  return [
    dict(r)
    for r in (await session.execute(text("SELECT file_name, journal_entry_id, upload_source FROM document_attachments WHERE company_id = :c"), {"c": company}))
    .mappings()
    .all()
  ]


async def entries(session: AsyncSession, company: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c AND status = 'posted'"), {"c": company})).scalar_one()


async def test_returns_401_when_not_authenticated(app: FastAPI, company: UUID) -> None:
  assert (await anonymous(app, "POST", url(INVOICE_ID))).status_code == 401


async def test_returns_404_when_the_invoice_does_not_exist(client: httpx.AsyncClient, company: UUID) -> None:
  assert (await client.post("/invoices/missing/mark-sent")).status_code == 404


async def test_returns_400_when_the_invoice_is_not_a_draft(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed(session, company, user, status="sent")
  assert (await client.post(url(INVOICE_ID))).status_code == 400


@pytest.mark.parametrize("currency", ["SEK", "EUR"])
async def test_rejects_an_invoice_without_a_payment_account_before_number_allocation(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy, currency: str
) -> None:
  await seed(session, company, user, settings={"invoice_payment_accounts": "{}", "bankgiro": None}, invoice_number=None, currency=currency)
  res = await client.post(url(INVOICE_ID))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_SEND_PAYMENT_ACCOUNT_MISSING"
  assert (await row(session))["invoice_number"] is None
  assert await entries(session, company) == 0
  assert render_spy.calls == []


async def test_archives_the_rendered_pdf_as_underlag_linked_to_the_journal_entry(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
) -> None:
  await seed(session, company, user)
  res = await client.post(url(INVOICE_ID))
  body = res.json()
  assert res.status_code == 200
  assert body["success"] is True
  invoice = await row(session)
  assert body["journal_entry_id"] == str(invoice["journal_entry_id"])
  assert res.headers["cache-control"] == "private, no-store"
  delivery = (await session.execute(text("SELECT channel, status, user_id FROM invoice_deliveries WHERE invoice_id = :i"), {"i": INVOICE_ID})).one()
  assert tuple(delivery) == ("manual", "marked_sent", user.id)
  assert len(render_spy.calls) == 1
  assert await documents(session, company) == [
    {"file_name": "Test Firma x Test AB Faktura nr F-2026010 20240615.pdf", "journal_entry_id": invoice["journal_entry_id"], "upload_source": "system"}
  ]


async def test_restores_the_draft_and_fails_closed_when_journal_entry_creation_fails(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user)

  async def fail(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("Period locked")

  monkeypatch.setattr(issue_and_book, "create_invoice_journal_entry", fail)
  res = await client.post(url(INVOICE_ID))
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "INVOICE_MARK_SENT_BOOK_FAILED"
  assert (await row(session))["status"] == "draft"
  assert await documents(session, company) == []


async def test_still_returns_200_when_pdf_archival_itself_fails(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user)

  async def offline(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("Storage offline")

  monkeypatch.setattr(issue_and_book, "upload_document", offline)
  res = await client.post(url(INVOICE_ID))
  body = res.json()
  assert res.status_code == 200
  assert body["success"] is True
  assert body["partial_failures"] == [{"step": "pdf_archive", "reason": "Fakturans PDF kunde inte arkiveras."}]


async def test_skips_pdf_archival_for_proforma_invoices(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
) -> None:
  proforma = UUID("52222222-2222-4222-8222-222222222222")
  await seed(session, company, user, id=proforma, invoice_number="PF-2026005", document_type="proforma")
  res = await client.post(url(proforma))
  assert res.status_code == 200
  assert res.json()["success"] is True
  assert await documents(session, company) == []
  assert render_spy.calls == []


async def seed_credit(session: AsyncSession, company: UUID, user: User, *, status: str = "draft", period: bool = True, **original: Any) -> None:
  """The original F-2026010 (sent, booked) and its credit note KR-F-2026010 with the same row."""
  customer = await seed(session, company, user, status="sent", period=period)
  if period:
    entry = await insert_draft_entry(session, company, user.id, source_id=INVOICE_ID, entry_date=date(2024, 6, 15))
    await session.execute(text("UPDATE invoices SET journal_entry_id = :j WHERE id = :i"), {"j": entry, "i": INVOICE_ID})
  if original:
    sets = ", ".join(f"{k} = :{k}" for k in original)
    await session.execute(text(f"UPDATE invoices SET {sets} WHERE id = :i"), {**original, "i": INVOICE_ID})
  await insert_invoice(
    session,
    company,
    user.id,
    id=CREDIT_ID,
    customer_id=customer,
    status=status,
    invoice_number="KR-F-2026010",
    invoice_date=date(2024, 6, 15),
    credited_invoice_id=INVOICE_ID,
    subtotal=-10000,
    vat_amount=-2500,
    total=-12500,
  )
  await session.execute(
    text("""
      INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount)
      VALUES (:i, 0, 'Consulting', -10, 'tim', 1000, -10000, 25, -2500)
    """),
    {"i": CREDIT_ID},
  )


async def test_issues_the_credit_note_and_uses_a_credit_note_filename_when_archiving_it(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
) -> None:
  await seed_credit(session, company, user)
  res = await client.post(url(CREDIT_ID))
  assert res.status_code == 200
  credit = await row(session, CREDIT_ID)
  assert credit["status"] == "sent"
  assert credit["journal_entry_id"] is not None
  assert (await row(session))["status"] == "credited"
  source = (await session.execute(text("SELECT source_type FROM journal_entries WHERE id = :j"), {"j": credit["journal_entry_id"]})).scalar_one()
  assert source == "credit_note"
  [document] = await documents(session, company)
  assert document["file_name"] == "Test Firma x Test AB Kreditfaktura nr KR-F-2026010 20240615.pdf"


async def test_falls_back_to_the_external_number_for_the_pdf_reference_on_a_self_billed_original(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
) -> None:
  await seed_credit(session, company, user)
  await session.execute(
    text("UPDATE invoices SET invoice_number = NULL, external_invoice_number = 'SB-2026-17', is_self_billed = true WHERE id = :i"), {"i": INVOICE_ID}
  )
  res = await client.post(url(CREDIT_ID))
  assert res.status_code == 200
  assert render_spy.last.original_invoice_number == "SB-2026-17"


async def test_fails_closed_and_restores_the_draft_when_credit_note_booking_cannot_start(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
) -> None:
  # No fiscal period covers the credit note's date: the reversing verifikat cannot be posted.
  await seed_credit(session, company, user, period=False)
  res = await client.post(url(CREDIT_ID))
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "INVOICE_CREDIT_ISSUE_INCOMPLETE"
  assert (await row(session, CREDIT_ID))["status"] == "draft"
  assert await documents(session, company) == []


async def test_repairs_a_sent_credit_note_without_running_the_draft_status_transition_again(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
) -> None:
  await seed_credit(session, company, user, status="sent")
  res = await client.post(url(CREDIT_ID))
  assert res.status_code == 200
  credit = await row(session, CREDIT_ID)
  assert credit["journal_entry_id"] is not None
  # The recovery records no second manual delivery: the status transition (and its delivery) ran before.
  assert (await session.execute(text("SELECT count(*) FROM invoice_deliveries WHERE invoice_id = :i"), {"i": CREDIT_ID})).scalar_one() == 0


async def test_returns_409_when_another_request_already_marked_the_draft_as_sent(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user)
  number = issue_and_book.ensure_invoice_number

  async def concurrent(*args: Any, **kwargs: Any) -> Any:
    result = await number(*args, **kwargs)
    await session.execute(text("UPDATE invoices SET status = 'sent' WHERE id = :i"), {"i": INVOICE_ID})
    return result

  monkeypatch.setattr(issue_and_book, "ensure_invoice_number", concurrent)
  res = await client.post(url(INVOICE_ID))
  assert res.status_code == 409
  assert await entries(session, company) == 0
  assert await documents(session, company) == []


async def test_returns_400_when_the_body_has_malformed_lines(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed(session, company, user)
  res = await client.post(url(INVOICE_ID), json={"lines": [{"account_number": "not-an-account", "debit_amount": -5}]})
  assert res.status_code == 400
  assert await entries(session, company) == 0


async def test_returns_400_when_custom_lines_do_not_balance(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed(session, company, user)
  lines = [{"account_number": "1510", "debit_amount": 12500, "credit_amount": 0}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 10000}]
  res = await client.post(url(INVOICE_ID), json={"lines": lines})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_MARK_SENT_LINES_UNBALANCED"
  assert await entries(session, company) == 0


async def test_returns_400_when_a_row_carries_both_debit_and_credit(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed(session, company, user)
  lines = [{"account_number": "1510", "debit_amount": 100, "credit_amount": 50}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 50}]
  res = await client.post(url(INVOICE_ID), json={"lines": lines})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_MARK_SENT_LINES_INVALID"


async def test_returns_400_when_custom_lines_use_a_29xx_interim_account(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed(session, company, user)
  lines = [
    {"account_number": "1510", "debit_amount": 12500, "credit_amount": 0},
    {"account_number": "2990", "debit_amount": 0, "credit_amount": 10000},
    {"account_number": "2611", "debit_amount": 0, "credit_amount": 2500},
  ]
  res = await client.post(url(INVOICE_ID), json={"lines": lines})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_MARK_SENT_LINES_INVALID"


async def test_books_user_edited_lines_verbatim_via_the_custom_lines_override(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user)
  schedules: list[Any] = []
  real = issue_and_book.create_schedules_for_customer_invoice

  async def record(*args: Any, **kwargs: Any) -> Any:
    schedules.append(args)
    return await real(*args, **kwargs)

  monkeypatch.setattr(issue_and_book, "create_schedules_for_customer_invoice", record)
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
      VALUES (:u, :c, '3041', 'Försäljning tjänster 25 %', 3, 'revenue', 'credit')
      ON CONFLICT DO NOTHING
    """),
    {"u": user.id, "c": company},
  )
  lines = [
    {"account_number": "1510", "debit_amount": 12500, "credit_amount": 0},
    {"account_number": "3041", "debit_amount": 0, "credit_amount": 10000},
    {"account_number": "2611", "debit_amount": 0, "credit_amount": 2500},
  ]
  res = await client.post(url(INVOICE_ID), json={"lines": lines})
  body = res.json()
  assert res.status_code == 200
  assert body["success"] is True
  entry = (await row(session))["journal_entry_id"]
  assert body["journal_entry_id"] == str(entry)
  # User-edited lines book exactly as reviewed: no accrual schedules.
  assert schedules == []
  booked = (
    await session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :j ORDER BY account_number"), {"j": entry}
    )
  ).all()
  assert [(a, float(d), float(c)) for a, d, c in booked] == [("1510", 12500.0, 0.0), ("2611", 0.0, 2500.0), ("3041", 0.0, 10000.0)]


async def test_renders_the_archived_pdf_as_if_already_sent(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
) -> None:
  await seed(session, company, user)
  res = await client.post(url(INVOICE_ID))
  assert res.status_code == 200
  # The in-memory invoice still reads 'draft' after the status flip; the render overrides it, or the archived
  # underlag would carry the UTKAST watermark.
  assert len(render_spy.calls) == 1
  assert render_spy.last.invoice["status"] == "sent"
  assert render_spy.last.invoice["invoice_number"] == "F-2026010"


async def lines_of(session: AsyncSession, entry_id: Any) -> list[tuple[str, float, float]]:
  rows = await session.execute(
    text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:j AS uuid) ORDER BY account_number"),
    {"j": str(entry_id)},
  )
  return [(account, float(debit), float(credit)) for account, debit, credit in rows]


class TestDeferredOriginalNeverBooked:
  """accounted#45: under deferred booking an unbooked original is booked first by the shared issue step; the dashboard
  door answers with both verifikat, or the refusal that names the fix."""

  async def test_books_the_original_first_and_answers_with_its_new_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed_credit(session, company, user)
    await session.execute(text("UPDATE invoices SET journal_entry_id = NULL WHERE id = :i"), {"i": INVOICE_ID})
    await upsert_settings(session, company, user.id, defer_invoice_booking=True)
    before = await entries(session, company)
    res = await client.post(url(CREDIT_ID))
    body = res.json()
    assert res.status_code == 200, body
    original = await row(session)
    credit = await row(session, CREDIT_ID)
    assert body["journal_entry_id"] == str(credit["journal_entry_id"])
    assert body["original_journal_entry_id"] == str(original["journal_entry_id"])
    assert await entries(session, company) == before + 2
    assert await lines_of(session, original["journal_entry_id"]) == [("1510", 12500.0, 0.0), ("2611", 0.0, 2500.0), ("3001", 0.0, 10000.0)]
    assert await lines_of(session, credit["journal_entry_id"]) == [("1510", 0.0, 12500.0), ("2611", 2500.0, 0.0), ("3001", 10000.0, 0.0)]
    assert (original["status"], float(original["remaining_amount"])) == ("credited", 0.0)

  async def test_refuses_with_the_code_that_names_the_fix_when_the_originals_period_is_locked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed_credit(session, company, user, period=False)
    await insert_fiscal_period(session, user.id, company, period_start=date(2024, 1, 1), period_end=date(2024, 12, 31), name="2024", is_closed=True)
    await insert_fiscal_period(session, user.id, company, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
    await session.execute(text("UPDATE invoices SET invoice_date = '2025-02-01' WHERE id = :i"), {"i": CREDIT_ID})
    await upsert_settings(session, company, user.id, defer_invoice_booking=True)
    res = await client.post(url(CREDIT_ID))
    assert res.status_code == 400
    error = res.json()["error"]
    assert error["code"] == "INVOICE_CREDIT_ORIGINAL_PERIOD_LOCKED"
    assert error["details"]["original_invoice_id"] == str(INVOICE_ID)
    assert error["details"]["failure_steps"] == ["original_booking"]
    assert (await row(session, CREDIT_ID))["status"] == "draft"
    assert (await row(session))["journal_entry_id"] is None
    assert await documents(session, company) == []


async def test_refuses_a_credit_note_imported_without_a_link(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  """It has no original to reference (ML 17 kap 22 §)."""
  await seed(session, company, user, total=-500)
  res = await client.post(url(INVOICE_ID))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_CREDIT_NOTE_NOT_ISSUABLE"
  assert await entries(session, company) == 0


async def test_marks_a_delivery_note_sent_without_a_verifikat(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
) -> None:
  """Its only way out of draft."""
  await seed(session, company, user, document_type="delivery_note", total=0, moms_ruta=None, vat_treatment="exempt")
  res = await client.post(url(INVOICE_ID))
  assert res.status_code == 200
  assert (await row(session))["status"] == "sent"
  assert await entries(session, company) == 0


class TestKontantfakturaPaidAtIssue:
  """crm#1281: a kontantfaktura is issued paid, with one cash verifikat."""

  PAID = {"paid_at_issue": {"account_number": "1930"}}

  async def seed(self, session: AsyncSession, company: UUID, user: User, **invoice: Any) -> None:
    await seed(session, company, user, **invoice)

  async def assert_untouched(self, session: AsyncSession, company: UUID) -> None:
    invoice = await row(session)
    assert (invoice["status"], invoice["invoice_number"]) == ("draft", None)
    assert await entries(session, company) == 0

  async def test_issues_the_invoice_paid_with_one_cash_verifikat_on_the_chosen_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await self.seed(session, company, user, remaining_amount=12500)
    res = await client.post(url(INVOICE_ID), json=self.PAID)
    body = res.json()
    assert res.status_code == 200, body
    invoice = await row(session)
    assert (body["success"], body["status"]) == (True, "paid")
    assert (invoice["status"], float(invoice["paid_amount"]), float(invoice["remaining_amount"])) == ("paid", 12500.0, 0.0)
    # One verifikat: the payment, booking the sale and never a 1510 registration, dated the fakturadatum.
    assert await entries(session, company) == 1
    assert await lines_of(session, body["journal_entry_id"]) == [("1930", 12500.0, 0.0), ("2611", 0.0, 2500.0), ("3001", 0.0, 10000.0)]
    booked = (await session.execute(text("SELECT entry_date FROM journal_entries WHERE id = CAST(:j AS uuid)"), {"j": body["journal_entry_id"]})).scalar_one()
    assert booked == date(2024, 6, 15)
    # The archived underlag is the paid receipt, on the cash verifikat.
    assert render_spy.last.invoice["status"] == "paid"
    assert [str(d["journal_entry_id"]) for d in await documents(session, company)] == [body["journal_entry_id"]]

  async def test_returns_400_for_a_payment_account_outside_19xx_1686_and_the_store_accounts(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await self.seed(session, company, user, invoice_number=None)
    await insert_store(session, company, user, {"klarna": {"mode": "book", "account": "1517"}, "faktura": {"mode": "skip"}})
    res = await client.post(url(INVOICE_ID), json={"paid_at_issue": {"account_number": "1510"}})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_PAID_AT_ISSUE_ACCOUNT_NOT_ALLOWED"
    assert res.json()["error"]["details"] == {"account_number": "1510", "provider_accounts": ["1517"]}
    await self.assert_untouched(session, company)

  async def test_returns_400_for_an_account_that_is_no_account_number(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await self.seed(session, company, user, invoice_number=None)
    res = await client.post(url(INVOICE_ID), json={"paid_at_issue": {"account_number": "19"}})
    assert res.status_code == 400
    await self.assert_untouched(session, company)

  @pytest.mark.parametrize("reason", ["not_invoice", "periodisering", "custom_lines"])
  async def test_refuses_a_kontantfaktura(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, reason: str) -> None:
    await self.seed(session, company, user, invoice_number=None, **({"document_type": "proforma"} if reason == "not_invoice" else {}))
    body: dict[str, Any] = dict(self.PAID)
    if reason == "periodisering":
      await session.execute(
        text("UPDATE invoice_items SET accrual_period_start = '2024-07-01', accrual_period_end = '2025-06-30' WHERE invoice_id = :i"), {"i": INVOICE_ID}
      )
    if reason == "custom_lines":
      body["lines"] = [
        {"account_number": "1510", "debit_amount": 12500, "credit_amount": 0},
        {"account_number": "3001", "debit_amount": 0, "credit_amount": 10000},
        {"account_number": "2611", "debit_amount": 0, "credit_amount": 2500},
      ]
    res = await client.post(url(INVOICE_ID), json=body)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_PAID_AT_ISSUE_NOT_ALLOWED"
    assert res.json()["error"]["details"]["reason"] == reason
    await self.assert_untouched(session, company)

  async def test_refuses_a_kontantfaktura_for_a_credit_note(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await seed_credit(session, company, user)
    before = await entries(session, company)
    res = await client.post(url(CREDIT_ID), json=self.PAID)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_PAID_AT_ISSUE_NOT_ALLOWED"
    assert res.json()["error"]["details"]["reason"] == "credit_note"
    assert (await row(session, CREDIT_ID))["status"] == "draft"
    assert await entries(session, company) == before

  async def test_answers_with_the_engines_own_refusal_and_leaves_the_draft_when_the_payment_cannot_be_booked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await self.seed(session, company, user)
    refusal = AccountsNotInChartError(["1930"])

    async def refused(*args: Any, **kwargs: Any) -> dict[str, Any]:
      return {"ok": False, "code": "BOOKKEEPING_ERROR", "error": refusal}

    monkeypatch.setattr(settle_invoice_payment, "settle_invoice_payment", refused)
    res = await client.post(url(INVOICE_ID), json=self.PAID)
    assert res.status_code >= 400
    assert res.json()["error"]["code"] == refusal.code
    assert (await row(session))["status"] == "draft"
    assert await documents(session, company) == []
    assert (await session.execute(text("SELECT count(*) FROM invoice_deliveries WHERE invoice_id = :i"), {"i": INVOICE_ID})).scalar_one() == 0


async def insert_store(session: AsyncSession, company: UUID, user: User, account_map: dict[str, Any]) -> None:
  await session.execute(
    text("""
      INSERT INTO webshop_store_settings (company_id, user_id, platform, store_scope, payment_method_account_map)
      VALUES (:c, :u, 'shopify', 'test', CAST(:m AS jsonb))
    """),
    {"c": company, "u": user.id, "m": json.dumps(account_map)},
  )
