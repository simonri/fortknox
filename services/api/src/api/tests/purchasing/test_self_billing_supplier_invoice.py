"""Ports of src/lib/supplier-invoices/__tests__/self-billing-create.test.ts (8) and self-billing-credit.test.ts (3):
självfaktura on the purchase side (crm#1367). The number is the database's (assign_self_billing_number), the parties are
frozen on the row, the document is archived after the registration, and what the document cannot lawfully carry yet is
refused before anything is drawn or written. It is credited with our own credit note from the same series, and never
deleted.

The TS mocked the tables, the verifikat builders and the archive; here the rows are real, the verifikat of `seams` is a
posted entry, and the archive is replaced but in TestArchiveSelfBillingDocument, which runs the real one (not in the TS).
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping import accruals_service
from api.bookkeeping import supplier_invoice_entries as entries
from api.bookkeeping.accruals_service import CancelSchedulesResult
from api.bookkeeping.fiscal_year_service import OperationContext
from api.models.user import User
from api.supplier_invoices import create as create_service
from api.supplier_invoices import credit as credit_module
from api.supplier_invoices.manage import delete_supplier_invoice
from api.supplier_invoices.self_billing import archive as archive_module
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.ledger.conftest import insert_period
from api.tests.purchasing.si_fakes import VALID_UUID, Seams, insert_si, insert_supplier, put, rows, seams, stub_registration
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["seams"]

log = structlog.get_logger("test")

SETTINGS: dict[str, Any] = {
  "accounting_method": "accrual",
  "vat_registered": True,
  "company_name": "Exempelbolaget AB",
  "org_number": "5566778899",
  "vat_number": "SE556677889901",
  "address_line1": "Storgatan 1",
  "address_line2": None,
  "postal_code": "111 22",
  "city": "Stockholm",
  "country": "SE",
  "self_billing_acceptance_text": None,
}
CARD: dict[str, Any] = {
  "name": "Exempel Energi AB",
  "org_number": "5599887766",
  "vat_number": "SE559988776601",
  "address_line1": "Bruksvägen 2",
  "postal_code": "662 30",
  "city": "Åmål",
  "bankgiro": "123-4567",
  "self_billing_agreement_ref": "Flexavtal 2026",
  "default_payment_terms": 30,
}


@dataclass
class Archive:
  """archiveSelfBillingDocument, replaced: its calls and its answer ("document": a stored document's id)."""

  document_id: str | None = "550e8400-e29b-41d4-a716-446655440009"
  calls: list[dict[str, Any]] = field(default_factory=list)

  async def __call__(self, _session: Any, _company_id: Any, _user_id: Any, _log: Any, **input_: Any) -> str | None:
    self.calls.append(input_)
    return self.document_id


@pytest.fixture
def archive(monkeypatch: pytest.MonkeyPatch) -> Archive:
  fake = Archive()
  monkeypatch.setattr(archive_module, "archive_self_billing_document", fake)
  return fake


@pytest_asyncio.fixture(autouse=True)
async def open_year(session: AsyncSession, company: UUID, user: User) -> None:
  await insert_period(session, company, user.id, start=date(2026, 1, 1), end=date(2026, 12, 31))


async def set_up(session: AsyncSession, company: UUID, user: User, card: dict[str, Any] | None = None, settings: dict[str, Any] | None = None) -> None:
  await stub_registration(session, company, user, settings={**SETTINGS, **(settings or {})}, supplier={**CARD, **(card or {})}, arrival=12)


def body(**overrides: Any) -> dict[str, Any]:
  payload = {
    "supplier_id": VALID_UUID,
    "is_self_billed": True,
    "invoice_date": "2026-09-30",
    "items": [
      {"description": "Flexintäkt augusti", "amount": 17564.15, "account_number": "4010", "vat_rate": 0.25},
      {"description": "Handelsavgift", "amount": -2107.7, "account_number": "4010", "vat_rate": 0.25},
    ],
    **overrides,
  }
  return {key: value for key, value in payload.items() if value is not None}


async def create(session: AsyncSession, company: UUID, s: Seams, payload: dict[str, Any], *, dry_run: bool = False) -> Any:
  return await create_service.create_supplier_invoice(session, company, s.user.id, log, payload, dry_run=dry_run)


async def stored(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  return await rows(session, "SELECT * FROM supplier_invoices WHERE company_id = :c ORDER BY arrival_number", c=company)


def codes(warnings: list[dict[str, Any]]) -> list[str]:
  return [w["code"] for w in warnings]


@pytest.mark.usefixtures("archive")
class TestCreateSelfBillingInvoice:
  async def test_previews_with_the_suppliers_agreement_and_terms_drawing_nothing(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await set_up(session, company, seams.user)
    result = await create(session, company, seams, body(), dry_run=True)
    assert result.ok and result.dry_run, result
    expected = {
      "is_self_billed": True,
      "supplier_invoice_number": None,
      "self_billing_number": None,
      "self_billing_agreement_ref": "Flexavtal 2026",
      # invoice_date + the supplier's 30 days
      "due_date": "2026-10-30",
    }
    assert {key: result.preview[key] for key in expected} == expected
    assert (seams.arrival_calls, seams.entry_calls) == (0, [])
    assert await stored(session, company) == []

  async def test_inserts_without_a_number_with_the_agreement_and_the_frozen_parties_then_archives_the_document(
    self, session: AsyncSession, company: UUID, seams: Seams, archive: Archive
  ) -> None:
    await set_up(session, company, seams.user)
    result = await create(session, company, seams, body(self_billing_agreement_ref=" Avtal 2026-03 "))
    assert result.ok, result
    [row] = await stored(session, company)
    # The number is the database's: SF- and the first of the company's series.
    assert (row["is_self_billed"], row["self_billing_number"], row["supplier_invoice_number"]) == (True, 1, "SF-001")
    assert row["self_billing_agreement_ref"] == "Avtal 2026-03"
    snapshot = row["self_billing_snapshot"]
    assert (snapshot["v"], snapshot["agreement_ref"], snapshot["credits"]) == (1, "Avtal 2026-03", None)
    assert (snapshot["seller"]["name"], snapshot["seller"]["vat_number"]) == ("Exempel Energi AB", "SE559988776601")
    assert (snapshot["buyer"]["name"], snapshot["buyer"]["org_number"]) == ("Exempelbolaget AB", "5566778899")
    assert snapshot["pay_to"]["bankgiro"] == "123-4567"

    [call] = archive.calls
    assert (call["supplier_invoice_id"], call["journal_entry_id"]) == (str(row["id"]), seams.entry_ids[0])
    assert (call["invoice"]["supplier_invoice_number"], call["invoice"]["is_credit_note"]) == ("SF-001", False)
    assert call["snapshot"] == snapshot
    assert result.invoice["document_id"] == archive.document_id
    assert "SELF_BILL_DOCUMENT_ARCHIVE_FAILED" not in codes(result.warnings)

  async def test_warns_and_keeps_the_registration_when_the_document_could_not_be_archived(
    self, session: AsyncSession, company: UUID, seams: Seams, archive: Archive
  ) -> None:
    await set_up(session, company, seams.user)
    archive.document_id = None
    result = await create(session, company, seams, body())
    assert result.ok, result
    assert "SELF_BILL_DOCUMENT_ARCHIVE_FAILED" in codes(result.warnings)
    [row] = await stored(session, company)
    assert str(row["registration_journal_entry_id"]) == seams.entry_ids[0]

  async def test_refuses_without_an_agreement_on_the_body_or_the_supplier_card(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await set_up(session, company, seams.user, {"self_billing_agreement_ref": None})
    result = await create(session, company, seams, body(), dry_run=True)
    assert (result.ok, result.code) == (False, "SI_SELF_BILL_AGREEMENT_MISSING")

  @pytest.mark.parametrize(
    ("card", "overrides", "reason"),
    [
      ({"supplier_type": "eu_business"}, {}, "reverse_charge"),
      ({}, {"currency": "EUR"}, "currency"),
      ({}, {"document_id": "550e8400-e29b-41d4-a716-446655440009"}, "document_id"),
    ],
  )
  async def test_refuses_reverse_charge_another_currency_and_a_document_of_the_suppliers(
    self, session: AsyncSession, company: UUID, seams: Seams, card: dict[str, Any], overrides: dict[str, Any], reason: str
  ) -> None:
    await set_up(session, company, seams.user, card)
    result = await create(session, company, seams, body(**overrides), dry_run=True)
    assert (result.ok, result.code) == (False, "SI_SELF_BILL_UNSUPPORTED")
    assert result.details["reason"] == reason

  async def test_names_every_party_field_the_document_needs_and_lacks_before_anything_is_drawn(
    self, session: AsyncSession, company: UUID, seams: Seams
  ) -> None:
    await set_up(session, company, seams.user, {"vat_number": None, "address_line1": None}, {"org_number": None})
    result = await create(session, company, seams, body())
    assert (result.ok, result.code) == (False, "SI_SELF_BILL_PARTY_INCOMPLETE")
    assert result.details == {"missing": ["seller.address", "seller.vat_number", "buyer.org_number"]}
    assert seams.arrival_calls == 0
    assert await stored(session, company) == []


class TestDueDateDefault:
  async def test_takes_invoice_date_plus_the_suppliers_payment_terms_when_the_body_has_no_due_date(
    self, session: AsyncSession, company: UUID, seams: Seams
  ) -> None:
    await set_up(session, company, seams.user, {"default_payment_terms": 10})
    result = await create(session, company, seams, body(is_self_billed=None, supplier_invoice_number="LF-1"), dry_run=True)
    assert result.ok, result
    assert (result.preview["due_date"], result.preview["is_self_billed"]) == ("2026-10-10", False)

  async def test_keeps_a_due_date_the_caller_gave(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await set_up(session, company, seams.user)
    result = await create(session, company, seams, body(is_self_billed=None, supplier_invoice_number="LF-1", due_date="2026-11-15"), dry_run=True)
    assert result.ok, result
    assert result.preview["due_date"] == "2026-11-15"


ORIGINAL_ID = "11111111-1111-4111-8111-111111111111"
SNAPSHOT: dict[str, Any] = {
  "v": 1,
  "seller": {
    "name": "Exempel Energi AB",
    "org_number": "5599887766",
    "vat_number": "SE559988776601",
    "address_line1": "Bruksvägen 2",
    "address_line2": None,
    "postal_code": "662 30",
    "city": "Åmål",
    "country": "SE",
  },
  "buyer": {
    "name": "Exempelbolaget AB",
    "org_number": "5566778899",
    "vat_number": None,
    "address_line1": "Storgatan 1",
    "address_line2": None,
    "postal_code": "111 22",
    "city": "Stockholm",
    "country": "SE",
  },
  "pay_to": {"bankgiro": "5050-1055", "plusgiro": None, "iban": None, "bic": None, "clearing_number": None, "account_number": None},
  "agreement_ref": "Flexavtal 2026",
  "acceptance_text": "Godkänd enligt avtalet.",
  "credits": None,
}


async def self_billed_original(session: AsyncSession, company: UUID, user: User, **overrides: Any) -> None:
  """An approved self-billing invoice of 1 250 (1 000 + 250 moms), SF-001 by the database."""
  await set_settings(session, company, accounting_method="accrual", bookkeeping_locked_through=None)
  await insert_supplier(session, company, user.id, name="Exempel Energi AB")
  await insert_si(
    session,
    company,
    user.id,
    **{
      "id": ORIGINAL_ID,
      "supplier_id": VALID_UUID,
      "supplier_invoice_number": None,
      "is_self_billed": True,
      "self_billing_agreement_ref": "Flexavtal 2026",
      "self_billing_snapshot": SNAPSHOT,
      "invoice_date": date(2026, 9, 30),
      "due_date": date(2026, 10, 30),
      "status": "approved",
      "subtotal": 1000,
      "vat_amount": 250,
      "total": 1250,
      "remaining_amount": 1250,
      "registration_journal_entry_id": await posted_entry(session, company, user),
      **overrides,
    },
  )
  await put(
    session,
    "supplier_invoice_items",
    {
      "supplier_invoice_id": ORIGINAL_ID,
      "sort_order": 0,
      "description": "Flex",
      "quantity": 1,
      "unit": "st",
      "unit_price": 1000,
      "line_total": 1000,
      "account_number": "4010",
      "vat_rate": 0.25,
      "vat_amount": 250,
    },
  )


@pytest.fixture
def credit_entries(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> list[str]:
  entry_ids: list[str] = []

  async def credit_entry(*_args: Any) -> dict[str, Any]:
    entry_ids.append(str(await posted_entry(session, company, user)))
    return {"id": entry_ids[-1]}

  async def cancel(*_args: Any, **_kwargs: Any) -> CancelSchedulesResult:
    return CancelSchedulesResult(cancelled_schedules=0, reversed_entries=0, failed_reversals=0)

  monkeypatch.setattr(entries, "create_supplier_credit_note_entry", credit_entry)
  monkeypatch.setattr(accruals_service, "cancel_schedules_for_source", cancel)
  monkeypatch.setattr(credit_module, "today_iso_stockholm", lambda: "2026-10-21")
  return entry_ids


def ctx(session: AsyncSession, company: UUID, user: User) -> OperationContext:
  return OperationContext(session=session, company_id=company, user_id=user.id, log=log)


class TestCreditSelfBillingInvoice:
  async def test_inserts_our_own_credit_note_from_the_series_under_the_agreement_naming_the_invoice_it_credits(
    self, session: AsyncSession, company: UUID, user: User, credit_entries: list[str], archive: Archive
  ) -> None:
    await self_billed_original(session, company, user)
    outcome = await credit_module.credit_supplier_invoice(ctx(session, company, user), ORIGINAL_ID, {})
    assert outcome.ok, outcome
    [row] = await rows(session, "SELECT * FROM supplier_invoices WHERE credited_invoice_id = :id", id=ORIGINAL_ID)
    assert (row["is_credit_note"], row["is_self_billed"], row["supplier_invoice_number"]) == (True, True, "SF-002")
    assert row["self_billing_agreement_ref"] == "Flexavtal 2026"
    assert row["self_billing_snapshot"] == {**SNAPSHOT, "credits": {"number": "SF-001", "invoice_date": "2026-09-30"}}
    [call] = archive.calls
    assert (call["supplier_invoice_id"], call["journal_entry_id"]) == (str(row["id"]), credit_entries[0])
    assert (call["invoice"]["supplier_invoice_number"], call["invoice"]["is_credit_note"]) == ("SF-002", True)
    assert [(item["description"], float(item["line_total"])) for item in call["items"]] == [("Flex", 1000.0)]
    assert outcome.data["credit_note"]["document_id"] == archive.document_id

  @pytest.mark.parametrize("input_", [{"supplier_credit_note_number": "K-1"}, {"document_id": VALID_UUID}, {"inbox_item_id": VALID_UUID}])
  @pytest.mark.usefixtures("credit_entries", "archive")
  async def test_refuses_a_supplier_credit_note_number_document_or_inbox_item_for_it(
    self, session: AsyncSession, company: UUID, user: User, input_: dict[str, Any]
  ) -> None:
    await self_billed_original(session, company, user)
    outcome = await credit_module.credit_supplier_invoice(ctx(session, company, user), ORIGINAL_ID, input_)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "SI_SELF_BILL_UNSUPPORTED", {"reason": "credit_input"})
    assert len(await stored(session, company)) == 1

  @pytest.mark.usefixtures("credit_entries", "archive")
  async def test_refuses_when_the_stored_snapshot_cannot_be_read(self, session: AsyncSession, company: UUID, user: User) -> None:
    """Not in the TS suite."""
    await self_billed_original(session, company, user, self_billing_snapshot={"v": 2})
    outcome = await credit_module.credit_supplier_invoice(ctx(session, company, user), ORIGINAL_ID, {})
    assert (outcome.ok, outcome.code, outcome.details) == (False, "SI_CREDIT_FAILED", {"step": "self_billing_snapshot"})
    assert len(await stored(session, company)) == 1


class TestDeleteSelfBillingInvoice:
  async def test_refuses_to_delete_an_issued_self_billing_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    await self_billed_original(session, company, user, status="registered", registration_journal_entry_id=None)
    outcome = await delete_supplier_invoice(ctx(session, company, user), ORIGINAL_ID)
    assert (outcome.ok, outcome.code) == (False, "SI_DELETE_SELF_BILLED")
    assert len(await stored(session, company)) == 1


class TestArchiveSelfBillingDocument:
  """The real archive.ts, which the TS suites only mocked."""

  async def test_a_registration_keeps_its_pdf_as_the_verifikats_underlag(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await set_up(session, company, seams.user)
    result = await create(session, company, seams, body())
    assert result.ok, result
    assert "SELF_BILL_DOCUMENT_ARCHIVE_FAILED" not in codes(result.warnings)
    [invoice] = await stored(session, company)
    [document] = await rows(session, "SELECT * FROM document_attachments WHERE company_id = :c", c=company)
    assert invoice["document_id"] == document["id"]
    assert str(document["journal_entry_id"]) == seams.entry_ids[0]
    assert (document["file_name"], document["mime_type"], document["upload_source"]) == (
      "Självfaktura SF-001 Exempel Energi AB.pdf",
      "application/pdf",
      "system",
    )

  async def test_a_failed_archive_warns_and_leaves_the_registration_and_no_document(
    self, session: AsyncSession, company: UUID, seams: Seams, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def fail(**_kwargs: Any) -> bytes:
      raise RuntimeError("no fonts")

    monkeypatch.setattr(archive_module, "render_self_billing_pdf", fail)
    await set_up(session, company, seams.user)
    result = await create(session, company, seams, body())
    assert result.ok, result
    assert "SELF_BILL_DOCUMENT_ARCHIVE_FAILED" in codes(result.warnings)
    [invoice] = await stored(session, company)
    assert invoice["document_id"] is None
    assert await rows(session, "SELECT id FROM document_attachments WHERE company_id = :c", c=company) == []
