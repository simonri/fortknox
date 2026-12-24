"""Port of src/lib/payments/orders/__tests__/invoice-document.test.ts (16): what the supplier's own document states beside what a payment
pays. The reads run over real invoices and document rows."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.conftest import insert_document, replica
from api.tests.fixtures.payment_orders import seed_supplier_invoice
from api.tests.fixtures.pg import Seeded
from api.transactions.payments.order_invoice_document import (
  check_against_document,
  invoice_document_facts,
  load_invoice_document_facts,
  reference_label,
  stated_payee_label,
  with_invoice_document,
)
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

DOC = "5b1f4b8e-8f0e-4d3a-9b7c-2a1e6f0c9d11"
LONG_NUMBER = "ABC/26/123456-7890/1/123456"


def checks(payee: str, reference: str) -> dict[str, str]:
  return {"payee": payee, "reference": reference}


class TestStatedPayeeLabel:
  def test_labels_the_account_the_document_states_the_way_the_paid_account_is_labelled(self) -> None:
    assert stated_payee_label({"payee_bankgiro": "5050-1055"}) == "BG 5050-1055"
    assert stated_payee_label({"payee_plusgiro": "123456-7"}) == "PG 123456-7"
    assert stated_payee_label({"payee_clearing": "8327-9", "payee_account": "123 456 789"}) == "83279 123456789"
    assert stated_payee_label({"payee_iban": "se45 5000 0000 0583 9825 7466"}) == "SE4550000000058398257466"

  def test_reads_the_giro_before_the_bank_account_as_the_payment_rules_do(self) -> None:
    assert stated_payee_label({"payee_bankgiro": "5402-0102", "payee_clearing": "3300", "payee_account": "1234567"}) == "BG 5402-0102"

  def test_answers_none_when_the_document_states_no_account(self) -> None:
    assert stated_payee_label({}) is None
    assert stated_payee_label({"payee_bankgiro": "  ", "payee_iban": None}) is None


def test_reference_label_calls_a_reference_of_digits_an_ocr_and_leaves_text_as_written() -> None:
  assert reference_label("4400 1122 33") == "OCR 4400112233"
  assert reference_label("F-2026-17") == "F-2026-17"


class TestInvoiceDocumentFacts:
  def test_reads_the_document_the_stated_account_and_reference_the_total_and_the_due_date(self) -> None:
    facts = invoice_document_facts(
      {
        "document_id": DOC,
        "payee_bankgiro": "5050-1055",
        "payment_reference": " 4400112233 ",
        "total": "737.50",
        "currency": "SEK",
        "due_date": "2026-10-20",
        "document": {"mime_type": "application/pdf", "file_name": "faktura.pdf"},
      }
    )
    assert facts == {
      "document_id": DOC,
      "mime_type": "application/pdf",
      "file_name": "faktura.pdf",
      "payee": "BG 5050-1055",
      "reference": "4400112233",
      "amount": Decimal("737.5"),
      "currency": "SEK",
      "due_date": "2026-10-20",
    }

  def test_answers_none_for_an_invoice_without_a_document_or_stated_details(self) -> None:
    keys = ("document_id", "mime_type", "file_name", "payee", "reference", "amount", "currency", "due_date")
    assert invoice_document_facts({"payment_reference": "", "total": None}) == dict.fromkeys(keys)


class TestCheckAgainstDocument:
  facts = {"payee": "BG 5050-1055", "reference": "4400 1122 33"}

  def reference(self, paid: str, stated: str, type_: str | None = None) -> str:
    payment = {"payee": "BG 5050-1055", "reference": paid, "referenceType": type_}
    return check_against_document(payment, {"payee": "BG 5050-1055", "reference": stated})["reference"]

  def test_same_the_payment_pays_the_stated_account_and_reference_however_they_are_spaced(self) -> None:
    assert check_against_document({"payee": "BG 5050-1055", "reference": "4400112233"}, self.facts) == checks("same", "same")
    assert check_against_document({"payee": "bg 50501055", "reference": "4400-1122-33"}, self.facts) == checks("same", "same")

  def test_differs_another_account_or_another_reference(self) -> None:
    assert check_against_document({"payee": "BG 5402-0102", "reference": "F-17"}, self.facts) == checks("differs", "differs")
    # A plusgiro with the same digits is still another account.
    plusgiro = {"payee": "PG 5050105-5", "reference": "4400112233"}
    assert check_against_document(plusgiro, {"payee": "BG 5050-1055", "reference": None})["payee"] == "differs"
    assert check_against_document({"payee": None}, self.facts) == checks("differs", "differs")

  def test_same_a_long_invoice_number_the_document_states_sent_cut_to_the_giro_message_field(self) -> None:
    assert self.reference("ABC/26/123456-7890/1/1234", LONG_NUMBER, "message") == "same"
    # Another number with the same start is still another reference.
    assert self.reference("ABC/26/123456-7890/1/9999", LONG_NUMBER, "message") == "differs"

  def test_differs_an_ocr_is_never_cut_so_one_that_matches_only_the_start_is_another_reference(self) -> None:
    stated = "1234 1234 1234 1234 1234 1230"
    assert self.reference("12341234123412341234", stated, "ocr") == "differs"
    # Without the type the check stays exact.
    assert self.reference("12341234123412341234", stated) == "differs"
    assert self.reference("123412341234123412341230", stated, "ocr") == "same"

  def test_missing_the_document_states_nothing_to_compare_with(self) -> None:
    paid = {"payee": "BG 5050-1055", "reference": "F-17"}
    assert check_against_document(paid, {"payee": None, "reference": None}) == checks("missing", "missing")
    assert check_against_document(paid, {"payee": " - ", "reference": ""}) == checks("missing", "missing")


class TestWithInvoiceDocument:
  line = {
    "supplier_invoice_id": "a",
    "payee": {"type": "bankgiro", "label": "BG 5050-1055", "source": "supplier"},
    "reference": {"type": "ocr", "value": "4400112233"},
  }

  def document(self, line: dict[str, Any], **stated: str) -> Any:
    return with_invoice_document(line, {"a": invoice_document_facts({"document_id": DOC, **stated})})["document"]

  def test_adds_the_document_and_the_comparison_to_a_line_leaving_the_line_itself_as_it_was(self) -> None:
    facts = invoice_document_facts({"document_id": DOC, "payee_bankgiro": "5402-0102", "payment_reference": "4400112233"})
    result = with_invoice_document(self.line, {"a": facts})
    assert {key: value for key, value in result.items() if key != "document"} == self.line
    assert result["document"] == {**facts, "checks": checks("differs", "same")}
    assert (facts["document_id"], facts["payee"]) == (DOC, "BG 5402-0102")

  def test_leaves_a_line_whose_invoice_was_not_read_untouched(self) -> None:
    assert with_invoice_document(self.line, {}) is self.line

  def test_passes_the_reference_type_on_so_only_a_message_is_compared_as_the_giro_field_cuts_it(self) -> None:
    for type_, answer in (("message", "same"), ("ocr", "differs")):
      line = {**self.line, "reference": {"type": type_, "value": "ABC/26/123456-7890/1/1234"}}
      assert self.document(line, payee_bankgiro="5050-1055", payment_reference=LONG_NUMBER)["checks"]["reference"] == answer


@pytest.mark.asyncio
class TestLoadInvoiceDocumentFacts:
  async def invoice(self, session: AsyncSession, company: UUID, user: User) -> UUID:
    invoice = (await seed_supplier_invoice(session, "100", Seeded(company_id=company, user_id=user.id, fiscal_period_id=uuid4()))).invoice_id
    document = await insert_document(session, company, user.id, file_name="scan.pdf")
    async with replica(session):
      await session.execute(
        text("UPDATE supplier_invoices SET document_id = :d, payment_reference = '4400112233', due_date = :due WHERE id = :id"),
        {"d": document, "due": date(2026, 10, 20), "id": invoice},
      )
    self.doc = str(document)
    return invoice

  async def test_reads_the_invoices_of_the_company_only_with_the_document_row(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await self.invoice(session, company, user)
    facts = await load_invoice_document_facts(session, company, [str(invoice)])
    assert facts == {
      str(invoice): {
        "document_id": self.doc,
        "mime_type": "application/pdf",
        "file_name": "scan.pdf",
        "payee": None,
        "reference": "4400112233",
        "amount": Decimal(100),
        "currency": "SEK",
        "due_date": "2026-10-20",
      }
    }
    assert await load_invoice_document_facts(session, uuid4(), [invoice]) == {}

  async def test_asks_nothing_for_no_invoices_and_raises_a_failed_read(self, session: AsyncSession, company: UUID) -> None:
    async with session.begin_nested() as broken:
      await session.execute(text("ALTER TABLE supplier_invoices RENAME TO supplier_invoices_gone"))
      assert await load_invoice_document_facts(session, company, []) == {}
      with pytest.raises(DBAPIError, match="supplier_invoices"):
        await load_invoice_document_facts(session, company, [uuid4()])
      await broken.rollback()
