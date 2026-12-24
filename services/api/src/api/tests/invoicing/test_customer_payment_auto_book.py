"""Port of src/lib/invoices/__tests__/customer-payment-auto-book.test.ts (18): which references count, which deposit splits count,
who the booking is committed as, and that a filed momsdeklaration stops a split. The booking itself is book_customer_bank_match's."""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.actor_context import CommitActor, get_actor, run_with_actor
from api.invoices import book_customer_bank_match as customer_match
from api.invoices import customer_payment_auto_book as auto_book
from api.invoices.customer_payment_auto_book import (
  auto_book_customer_payment,
  auto_book_split_deposit,
  exact_reference_split_allocations,
  invoice_named_exactly,
  ocr_shaped_reference,
  read_customer_payment_auto_book,
)
from api.invoices.service import OperationOutcome
from api.tests.banking.categorize_fakes import set_settings
from api.tests.banking.ingest_world import failing_statement
from api.tests.fixtures.bankgiro_parts import customer_invoice, part
from api.transactions import match_batch
from sqlalchemy.ext.asyncio import AsyncSession

# 202600425's printed OCR (its digits and a Luhn check digit).
OCR_425 = "2026004255"
A = customer_invoice("inv-a", "202600425", 1000)
B = customer_invoice("inv-b", "202600426", 1000)
KEY = CommitActor("api_key", "key", Decimal(500))


def suggestion(seq: int, invoice_id: str, reason: str = "ocr_exact") -> dict[str, Any]:
  return {"seq": seq, "suggested_invoice_id": invoice_id, "suggested_supplier_invoice_id": None, "suggestion_reason": reason}


def test_reads_digits_with_spaces_between_groups_of_at_least_four_digits() -> None:
  assert ocr_shaped_reference("2026 0042 5") == "202600425"
  assert ocr_shaped_reference(" 12345 ") == "12345"


def test_reads_a_field_with_words_or_other_signs_as_a_message() -> None:
  for reference in ("Faktura 202600425", "Hyra 2026-11", "2026-11", "123", "", "1234\n5678", None):
    assert ocr_shaped_reference(reference) is None, reference


class TestInvoiceNamedExactly:
  def test_names_the_one_invoice_whose_printed_ocr_or_invoice_number_the_reference_is(self) -> None:
    assert invoice_named_exactly(OCR_425, "SEK", [A, B]) is A
    assert invoice_named_exactly("202600426", "SEK", [A, B]) is B

  def test_names_nothing_in_another_currency_for_a_message_or_when_two_invoices_share_the_key(self) -> None:
    assert invoice_named_exactly("202600425", "EUR", [A, B]) is None
    assert invoice_named_exactly("Faktura 202600425", "SEK", [A, B]) is None
    assert invoice_named_exactly("202600425", "SEK", [A, customer_invoice("inv-twin", "A-202600425", 1000)]) is None

  def test_names_nothing_by_a_key_too_short_to_trust_on_its_own(self) -> None:
    # The printed OCR of invoice 12 has three digits: under the floor.
    assert invoice_named_exactly("125", "SEK", [customer_invoice("inv-short", "12", 1000)]) is None


class TestExactReferenceSplitAllocations:
  B = customer_invoice("inv-b", "202600426", 500)

  def allocate(self, parts: list[tuple[str | None, float]], suggested: list[tuple[str, str]]) -> Any:
    return exact_reference_split_allocations(
      [part(reference=ref, amount=amount) for ref, amount in parts], [suggestion(i + 1, *s) for i, s in enumerate(suggested)], [A, self.B]
    )

  def test_allocates_each_part_to_the_invoice_its_ocr_names(self) -> None:
    both = [("inv-a", "ocr_exact"), ("inv-b", "ocr_exact")]
    assert self.allocate([(OCR_425, 1000), ("202600426", 400)], both) == [
      {"invoice_id": "inv-a", "amount": 1000},
      {"invoice_id": "inv-b", "amount": 400},
    ]

  def test_leaves_the_split_a_suggestion_when_one_part_was_matched_by_anything_but_its_ocr(self) -> None:
    assert self.allocate([("202600425", 1000), (None, 500)], [("inv-a", "ocr_exact"), ("inv-b", "amount_only")]) is None

  def test_leaves_the_split_a_suggestion_when_a_part_pays_more_than_is_left_or_two_parts_name_one_invoice(self) -> None:
    assert self.allocate([("202600425", 1000), ("202600426", 600)], [("inv-a", "ocr_exact"), ("inv-b", "ocr_exact")]) is None
    assert self.allocate([("202600425", 400), ("202600425", 400)], [("inv-a", "ocr_exact"), ("inv-a", "ocr_exact")]) is None

  def test_leaves_the_split_a_suggestion_when_the_ocr_names_another_invoice_than_the_one_suggested(self) -> None:
    assert self.allocate([("202600425", 500), ("202600426", 500)], [("inv-b", "ocr_exact"), ("inv-a", "ocr_exact")]) is None


@pytest.mark.asyncio
class TestAutoBookCustomerPayment:
  @pytest.fixture
  def booked(self, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    async def book(ctx: Any, input_: Any) -> dict[str, Any]:
      calls.append((ctx, input_, get_actor()))
      return {"ok": True, "journalEntryId": "je-1"}

    monkeypatch.setattr(customer_match, "book_customer_bank_match", book)
    return calls

  async def test_books_through_the_persons_booking_function_as_the_system_actor_with_the_rule_as_the_basis(
    self, session: AsyncSession, booked: list[Any]
  ) -> None:
    assert (await auto_book_customer_payment(session, "company-1", "user-1", None, {"id": "tx-1"}, {"id": "inv-a"}))["ok"]
    [(ctx, input_, actor)] = booked
    assert (ctx.company_id, ctx.user_id) == ("company-1", "user-1")
    assert (actor.type, actor.label) == ("system", "Kundbetalning med OCR")
    assert input_ == {
      "transactionId": "tx-1",
      "invoiceId": "inv-a",
      "overrideVia": "auto_exact_reference",
      "unattended": {
        "match": {"method": "auto_exact_reference", "confidence": 0.99},
        "linkBasis": {"basis": "rule_ocr_reference", "evidence": {"rule_id": "customer_payment_exact_reference", "score": 0.99}},
      },
    }

  async def test_keeps_a_key_as_the_actor_so_its_unattended_ceiling_still_caps_the_booking(self, session: AsyncSession, booked: list[Any]) -> None:
    await run_with_actor(KEY, lambda: auto_book_customer_payment(session, "company-1", "user-1", None, {"id": "tx-1"}, {"id": "inv-a"}))
    assert booked[0][2] is KEY


PREVIEW = {
  "expected_entry_date": "2026-11-20",
  "expected_lines": [
    {"account_number": "1930", "description": "", "debit": 1400, "credit": 0},
    {"account_number": "1510", "description": "", "debit": 0, "credit": 1400},
  ],
}
DRY = OperationOutcome(ok=True, dry_run=True, preview=PREVIEW)
BOOKED = OperationOutcome(ok=True, data={"journal_entry_id": "je-split"})


@pytest.mark.asyncio
class TestAutoBookSplitDeposit:
  @pytest.fixture(autouse=True)
  def seams(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
    self.session = session
    self.answers: list[Any] = []
    self.batches: list[Any] = []
    self.filed: Any = None
    self.filed_calls: list[Any] = []

    async def batch(_session: Any, company_id: Any, user_id: Any, _log: Any, transaction_id: Any, body: Any, **options: Any) -> Any:
      self.batches.append((company_id, user_id, transaction_id, body, options))
      return self.answers.pop(0)

    async def filed(_session: Any, company_id: Any, posting: Any, source: str) -> Any:
      self.filed_calls.append((company_id, posting, source))
      return self.filed

    monkeypatch.setattr(match_batch, "match_transaction_batch", batch)
    monkeypatch.setattr(auto_book, "filed_period_voucher_warning", filed)

  async def book(self, *answers: Any) -> dict[str, Any]:
    self.answers.extend(answers)
    ctx = {"session": self.session, "company_id": "company-1", "user_id": "user-1", "log": None}
    return await auto_book_split_deposit(ctx, "tx-1", [{"invoice_id": "inv-a", "amount": 1000}, {"invoice_id": "inv-b", "amount": 400}])

  async def test_books_the_samlingsverifikat_after_its_dry_run_passes_the_filed_period_check(self) -> None:
    assert await self.book(DRY, BOOKED) == {"ok": True, "journalEntryId": "je-split"}
    body = {
      "allocations": [
        {"kind": "customer_invoice", "invoice_id": "inv-a", "amount": 1000},
        {"kind": "customer_invoice", "invoice_id": "inv-b", "amount": 400},
      ]
    }
    assert self.batches == [
      ("company-1", "user-1", "tx-1", body, {"dry_run": True}),
      ("company-1", "user-1", "tx-1", body, {"via": "auto_exact_reference"}),
    ]
    lines = [
      {"account_number": "1930", "debit_amount": 1400, "credit_amount": 0},
      {"account_number": "1510", "debit_amount": 0, "credit_amount": 1400},
    ]
    assert self.filed_calls == [("company-1", {"entry_date": "2026-11-20", "lines": lines}, "bank_row")]

  async def test_books_nothing_when_the_verifikat_would_move_a_filed_momsdeklaration(self) -> None:
    self.filed = {"code": "VAT_PERIOD_ALREADY_FILED", "details": {"entry_date": "2026-11-20"}}
    refused = await self.book(DRY)
    assert (refused["ok"], refused["code"]) == (False, "MATCH_INVOICE_UNATTENDED_FILED_VAT_PERIOD")
    assert len(self.batches) == 1

  async def test_books_nothing_above_a_keys_unattended_ceiling_priced_on_the_dry_run(self) -> None:
    refused = await run_with_actor(CommitActor("api_key", "key", Decimal(1000)), lambda: self.book(DRY))
    assert refused == {"ok": False, "code": "UNATTENDED_COMMIT_LIMIT_EXCEEDED", "details": {"attempted": 1400, "limit": 1000}}
    assert len(self.batches) == 1

  async def test_books_within_a_keys_unattended_ceiling(self) -> None:
    assert (await run_with_actor(CommitActor("api_key", "key", Decimal(5000)), lambda: self.book(DRY, BOOKED)))["ok"]

  async def test_books_nothing_when_the_dry_run_refuses(self) -> None:
    refused = await self.book(OperationOutcome(ok=False, code="BATCH_TX_POSSIBLE_DUPLICATE"))
    assert (refused["ok"], refused["code"]) == (False, "BATCH_TX_POSSIBLE_DUPLICATE")
    assert len(self.batches) == 1


@pytest.mark.asyncio
class TestReadCustomerPaymentAutoBook:
  async def test_is_on_only_when_the_company_switched_it_on(self, session: AsyncSession, company: Any) -> None:
    assert await read_customer_payment_auto_book(session, company) is False
    await set_settings(session, company, auto_book_customer_payments=False)
    assert await read_customer_payment_auto_book(session, company) is False
    await set_settings(session, company, auto_book_customer_payments=True)
    assert await read_customer_payment_auto_book(session, company) is True

  async def test_is_off_on_any_failed_read(self, session: AsyncSession, company: Any) -> None:
    await set_settings(session, company, auto_book_customer_payments=True)
    async with failing_statement(session, "auto_book_customer_payments"):
      assert await read_customer_payment_auto_book(session, company) is False
