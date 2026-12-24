"""Port of src/lib/invoices/__tests__/invoice-matching.test.ts (64 cases): the transaction -> customer invoice matcher
(api.invoices.invoice_matching).

The TS served the candidate read and the status-leak guard's invoice_payments read from a mocked Supabase; here the
invoices, their customers and their payment rows are rows of the company, and the matcher runs its own SQL. A queued
`{ error }` on the candidate read is a statement the database refuses (failing_reads). The bank row stays the in-memory
object the TS passed (makeTransaction's defaults). Invoices the TS gave the same default number get distinct numbers
(the column is unique per company); none of those cases reads the number.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices import service as invoices_service
from api.invoices.invoice_matching import (
  InvoiceMatch,
  InvoiceMatchResult,
  amounts_match_exact,
  amounts_match_fuzzy,
  best_invoice_match,
  calculate_match_score,
  customer_name_matches,
  load_invoice_match_pool,
  match_invoice_candidates,
)
from api.models.user import User
from api.payment_files import service as luhn
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.session_sharing_world import failing_reads
from api.tests.invoicing.conftest import insert_customer, insert_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def candidates_for(session: AsyncSession, company: UUID, tx: dict[str, Any]) -> InvoiceMatchResult:
  """The batch path for a batch of one: load the pool, score the row."""
  return match_invoice_candidates(tx, await load_invoice_match_pool(session, company))


async def matches_for(session: AsyncSession, company: UUID, tx: dict[str, Any]) -> list[InvoiceMatch]:
  return (await candidates_for(session, company, tx))["matches"]


async def best_for(session: AsyncSession, company: UUID, tx: dict[str, Any], min_confidence: float = 0.80) -> InvoiceMatch | None:
  return best_invoice_match(tx, await load_invoice_match_pool(session, company), min_confidence)


def make_transaction(**overrides: Any) -> dict[str, Any]:
  """tests/helpers.ts makeTransaction, the fields the matcher reads."""
  return {
    "id": str(uuid4()),
    "cash_account_id": None,
    "description": "ICA MAXI STOCKHOLM",
    "amount": -299.0,
    "currency": "SEK",
    "merchant_name": "ICA Maxi",
    **overrides,
  }


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user
    self._n = 0

  async def invoice(self, *, customer: str | None = None, invoice_number: str | None = ..., **columns: Any) -> str:  # type: ignore[assignment]
    """makeInvoice with the given overrides; `customer` names the embedded customer (None: no customer)."""
    if invoice_number is ...:
      self._n += 1
      invoice_number = f"F-20249{self._n:02d}"
    customer_id = await insert_customer(self.session, self.company, self.user.id, customer) if customer else None
    columns.setdefault("remaining_amount", columns.get("total", Decimal(12500)))
    return str(await insert_invoice(self.session, self.company, self.user.id, invoice_number=invoice_number, customer_id=customer_id, **columns))

  async def paid_by_voucher(self, invoice_id: str) -> None:
    entry = await posted_entry(self.session, self.company, self.user)
    await self.session.execute(
      text(
        "INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, journal_entry_id) VALUES (:u, :c, :i, '2026-05-10', 1000, :je)"
      ),
      {"u": self.user.id, "c": self.company, "i": invoice_id, "je": entry},
    )

  async def cash_account(self, ledger_account: str) -> str:
    cash_id = uuid4()
    await self.session.execute(
      text("""INSERT INTO cash_accounts (id, company_id, ledger_account, currency, source, enabled, is_primary)
              VALUES (:id, :c, :l, 'SEK', 'manual', true, false)"""),
      {"id": cash_id, "c": self.company, "l": ledger_account},
    )
    return str(cash_id)


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user)


# ============================================================
# amountsMatchExact
# ============================================================


class TestAmountsMatchExact:
  def test_matches_identical_amounts(self) -> None:
    assert amounts_match_exact(1000, 1000) is True

  def test_matches_amounts_differing_only_in_floating_point_noise(self) -> None:
    assert amounts_match_exact(1000.004, 1000) is True

  def test_rejects_amounts_differing_by_0_01(self) -> None:
    assert amounts_match_exact(1000.01, 1000) is False


# ============================================================
# amountsMatchFuzzy
# ============================================================


class TestAmountsMatchFuzzy:
  def test_matches_amounts_within_1_percent_tolerance(self) -> None:
    assert amounts_match_fuzzy(990, 1000) is True

  def test_rejects_amounts_outside_1_percent_tolerance(self) -> None:
    assert amounts_match_fuzzy(980, 1000) is False

  def test_returns_false_when_invoice_total_is_0(self) -> None:
    assert amounts_match_fuzzy(100, 0) is False

  def test_caps_tolerance_at_500_sek_for_large_invoices(self) -> None:
    assert amounts_match_fuzzy(100600, 100000) is False
    assert amounts_match_fuzzy(100400, 100000) is True


# ============================================================
# customerNameMatches
# ============================================================


class TestCustomerNameMatches:
  def test_matches_when_significant_word_appears_in_description(self) -> None:
    assert customer_name_matches("Kontorsbolaget AB", "Betalning Kontorsbolaget", None) is True

  def test_ignores_words_shorter_than_3_characters(self) -> None:
    assert customer_name_matches("AB", "AB payment", None) is False

  def test_matches_against_merchant_name(self) -> None:
    assert customer_name_matches("Kontorsbolaget", "Random description", "Kontorsbolaget AB") is True

  def test_returns_false_when_customer_name_is_undefined(self) -> None:
    assert customer_name_matches(None, "Description", None) is False

  def test_is_case_insensitive(self) -> None:
    assert customer_name_matches("KONTORSBOLAGET", "betalning kontorsbolaget", None) is True


# ============================================================
# calculateMatchScore
# ============================================================


def _tx(**overrides: Any) -> dict[str, Any]:
  return make_transaction(**{"amount": 12500, "description": "Betalning Kundnamn AB", "merchant_name": None, **overrides})


def _inv(**overrides: Any) -> dict[str, Any]:
  return {"total": 12500, "currency": "SEK", "customer": {"name": "Kundnamn AB"}, **overrides}


class TestCalculateMatchScore:
  def test_returns_0_95_for_exact_amount_and_customer_name_match(self) -> None:
    assert calculate_match_score(_tx(), _inv())["confidence"] == 0.95

  def test_returns_0_80_for_exact_amount_without_customer_match(self) -> None:
    score = calculate_match_score(_tx(description="Random payment", merchant_name=None), _inv(customer={"name": "Completely Different Co"}))
    assert score["confidence"] == 0.80

  def test_returns_0_70_for_fuzzy_amount_and_customer_name_match(self) -> None:
    assert calculate_match_score(_tx(amount=12375), _inv())["confidence"] == 0.70

  def test_returns_0_50_for_fuzzy_amount_without_customer_match(self) -> None:
    score = calculate_match_score(_tx(amount=12375, description="Random", merchant_name=None), _inv(customer={"name": "Completely Different Co"}))
    assert score["confidence"] == 0.50

  def test_returns_0_confidence_when_no_amount_match(self) -> None:
    assert calculate_match_score(_tx(amount=99999), _inv())["confidence"] == 0


# ============================================================
# loadInvoiceMatchPool + matchInvoiceCandidates
# ============================================================

SENT = {"status": "sent", "total": Decimal(12500), "remaining_amount": Decimal(12500), "currency": "SEK"}


@pytest.mark.asyncio
class TestMatchInvoiceCandidates:
  async def test_returns_empty_for_expense_transactions(self) -> None:
    invoice = {"id": str(uuid4()), "invoice_number": "F-2024001", "total": 1000, "status": "sent", "remaining_amount": 1000, "currency": "SEK"}
    assert match_invoice_candidates(make_transaction(amount=-1000, reference="F-2024001"), {"invoices": [invoice]})["matches"] == []

  async def test_returns_empty_when_the_query_errors(self, session: AsyncSession, company: UUID, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.invoice(**SENT)
    with failing_reads(session, monkeypatch, "invoices") as refused:
      assert await matches_for(session, company, make_transaction(amount=12500)) == []
    assert refused

  async def test_never_proposes_a_quote_or_proforma(self, session: AsyncSession, company: UUID, world: World) -> None:
    for document_type in ("quote", "proforma", "delivery_note"):
      await world.invoice(**{**SENT, "document_type": document_type})
    assert await matches_for(session, company, make_transaction(amount=12500, description="Betalning", merchant_name=None)) == []

  async def test_breaks_a_confidence_tie_in_favour_of_the_account_the_money_landed_on(self, session: AsyncSession, company: UUID, world: World) -> None:
    ca_1931 = await world.cash_account("1931")
    # The candidate read orders by id: the default-account invoice comes first, so only the tie-break lifts the other.
    await world.invoice(id=UUID(int=1), invoice_number="F-1", **SENT)
    landed = await world.invoice(id=UUID(int=2**128 - 1), invoice_number="F-2", payment_cash_account_id=ca_1931, **SENT)
    tx = make_transaction(amount=12500, description="Betalning", merchant_name=None, cash_account_id=ca_1931)
    result = await matches_for(session, company, tx)
    assert len(result) == 2
    assert result[0]["confidence"] == result[1]["confidence"]
    assert result[0]["invoice"]["id"] == landed

  async def test_matches_by_ocr_reference_with_confidence_0_99(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(invoice_number="F-2024001", **SENT)
    result = await matches_for(session, company, make_transaction(amount=12500, reference="F-2024001"))
    assert len(result) == 1
    assert result[0]["confidence"] == 0.99
    assert "OCR-referens" in result[0]["matchReason"]

  async def test_matches_the_ocr_the_invoice_printed(self, session: AsyncSession, company: UUID, world: World) -> None:
    printed_ocr = luhn.generate_ocr_reference("F-2024001")
    assert printed_ocr == "20240016"
    await world.invoice(invoice_number="F-2024001", **SENT)
    result = await matches_for(session, company, make_transaction(amount=12500, reference=printed_ocr))
    assert len(result) == 1
    assert result[0]["confidence"] == 0.99
    assert "OCR-referens" in result[0]["matchReason"]

  async def test_matches_an_ocr_reference_written_with_separators(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(invoice_number="F-2024001", **SENT)
    result = await matches_for(session, company, make_transaction(amount=12500, reference="2024 0016"))
    assert len(result) == 1
    assert result[0]["confidence"] == 0.99

  async def test_a_wrong_check_digit_is_not_an_ocr_match(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(invoice_number="F-2024001", **SENT)
    result = await matches_for(session, company, make_transaction(amount=12500, reference="20240017", merchant_name=None))
    assert len(result) == 1
    assert result[0]["confidence"] == 0.80
    assert "OCR-referens" not in result[0]["matchReason"]

  async def test_matches_bankgirots_length_digit_ocr_and_not_one_whose_length_digit_is_wrong(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    # An invoice printed by another system: 316 + length digit 5 + check digit 8.
    assert luhn.generate_length_digit_ocr_reference("316") == "31658"
    invoice = await world.invoice(invoice_number="316", **SENT)
    result = await matches_for(session, company, make_transaction(amount=12500, reference="31658"))
    assert [(m["invoice"]["id"], m["confidence"]) for m in result] == [(invoice, 0.99)]
    assert "OCR-referens" in result[0]["matchReason"]

    # 3164 + Luhn 1 is a valid OCR, but its length digit is not its length.
    wrong = await matches_for(session, company, make_transaction(amount=12500, reference="31641", merchant_name=None))
    assert [m["confidence"] for m in wrong] == [0.80]
    assert "OCR-referens" not in wrong[0]["matchReason"]

  async def test_reads_a_reference_as_an_invoice_number_before_another_invoices_length_digit_ocr(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    await world.invoice(invoice_number="316", **SENT)
    own = await world.invoice(invoice_number="31658", **SENT)
    result = await matches_for(session, company, make_transaction(amount=12500, reference="31658"))
    assert [m["invoice"]["id"] for m in result] == [own]

  async def test_reads_the_length_digit_ocr_in_the_bank_text_ranked_below_the_older_forms(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    i1316 = await world.invoice(invoice_number="1316", **SENT)
    with_length = luhn.generate_length_digit_ocr_reference("1316")
    assert with_length == "131664"
    tx = make_transaction(amount=400, description=f"{with_length} Inbetalning", merchant_name=None, reference=None)
    assert [(m["invoice"]["id"], m["confidence"]) for m in await matches_for(session, company, tx)] == [(i1316, 0.85)]

    # Inside a longer digit run it is not the reference.
    assert await matches_for(session, company, {**tx, "description": f"9{with_length} Inbetalning"}) == []

    # 131664 is also invoice 131664's own number: that reading stands alone.
    own = await world.invoice(invoice_number="131664", **SENT)
    assert [m["invoice"]["id"] for m in await matches_for(session, company, tx)] == [own]

  async def test_falls_back_to_0_85_for_an_ocr_in_the_bank_text(self, session: AsyncSession, company: UUID, world: World) -> None:
    ocr_invoice = await world.invoice(invoice_number="F-2024001", **SENT)
    amount_invoice = await world.invoice(invoice_number="F-2024002", **{**SENT, "total": Decimal(9000), "remaining_amount": Decimal(9000)})
    tx = make_transaction(amount=9000, description=f"Inbetalning {luhn.generate_ocr_reference('F-2024001')}", merchant_name=None, reference=None)
    result = await matches_for(session, company, tx)
    assert len(result) == 2
    assert result[0]["invoice"]["id"] == ocr_invoice
    assert result[0]["confidence"] == 0.85
    assert "banktexten" in result[0]["matchReason"]
    assert result[1]["invoice"]["id"] == amount_invoice
    assert result[1]["confidence"] == 0.80

  async def test_a_short_digit_run_in_the_bank_text_is_not_a_reference(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(invoice_number="701", **SENT)
    tx = make_transaction(amount=9000, description="Kortköp 701", merchant_name=None, reference=None)
    assert await matches_for(session, company, tx) == []

  async def _credit_note(self, world: World) -> None:
    original = await world.invoice(invoice_number="F-2024001", status="draft")
    await world.invoice(
      invoice_number="KR-F-2024001", status="sent", total=Decimal(-12500), remaining_amount=Decimal(-12500), credited_invoice_id=original, currency="SEK"
    )

  async def test_never_suggests_a_credit_note_even_when_the_printed_ocr_matches(self, session: AsyncSession, company: UUID, world: World) -> None:
    await self._credit_note(world)
    tx = make_transaction(amount=12500, reference=luhn.generate_ocr_reference("KR-F-2024001"))
    assert await matches_for(session, company, tx) == []

  async def test_never_suggests_a_credit_note_even_when_its_ocr_reference_matches(self, session: AsyncSession, company: UUID, world: World) -> None:
    await self._credit_note(world)
    assert await matches_for(session, company, make_transaction(amount=12500, reference="KR-F-2024001")) == []

  async def test_returns_immediately_on_ocr_match(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(invoice_number="F-2024001", **SENT)
    await world.invoice(invoice_number="F-2024002", customer="Test match description", **SENT)
    result = await matches_for(session, company, make_transaction(amount=12500, reference="F-2024001"))
    assert len(result) == 1
    assert result[0]["confidence"] == 0.99

  async def test_scores_exact_amount_and_customer_name_at_0_95(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(customer="Testbolaget AB", **SENT)
    result = await matches_for(session, company, make_transaction(amount=12500, description="Betalning Testbolaget", reference=None))
    assert len(result) == 1
    assert result[0]["confidence"] == 0.95
    assert result[0]["matchReason"] == "Exakt belopp (12500 SEK) och kundnamn matchar"

  async def test_scores_exact_amount_only_at_0_80(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(customer="Completely Different Name", **SENT)
    result = await matches_for(session, company, make_transaction(amount=12500, description="Unrelated text", merchant_name=None, reference=None))
    assert len(result) == 1
    assert result[0]["confidence"] == 0.80

  async def test_sorts_matches_by_confidence_descending(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(customer="Nope Corp", **SENT)
    await world.invoice(customer="Testbolaget AB", **SENT)
    tx = make_transaction(amount=12500, description="Betalning Testbolaget", merchant_name=None, reference=None)
    result = await matches_for(session, company, tx)
    assert [m["confidence"] for m in result] == [0.95, 0.80]

  async def test_filters_out_matches_below_the_0_50_threshold(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(customer="Irrelevant", **{**SENT, "total": Decimal(50000), "remaining_amount": Decimal(50000)})
    tx = make_transaction(amount=99999, description="No match", merchant_name=None, reference=None)
    assert await matches_for(session, company, tx) == []

  async def test_uses_remaining_amount_for_partially_paid_invoices(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(customer="Different", total=Decimal(12500), remaining_amount=Decimal(5000), status="partially_paid", currency="SEK")
    result = await matches_for(session, company, make_transaction(amount=5000, description="Unrelated", merchant_name=None, reference=None))
    assert len(result) == 1
    assert result[0]["confidence"] == 0.80

  async def test_skips_invoices_with_non_matching_currency(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(customer="Different", **{**SENT, "currency": "EUR", "total_sek": None})
    tx = make_transaction(amount=12500, currency="SEK", description="Payment", merchant_name=None, reference=None)
    assert await matches_for(session, company, tx) == []


# ============================================================
# matchInvoiceCandidates: a reference in the bank text is a whole number
# ============================================================


@pytest.mark.asyncio
class TestReferenceInBankText:
  async def _suggest_for(self, session: AsyncSession, company: UUID, world: World, description: str, invoice_number: str) -> list[InvoiceMatch]:
    # The amount never lines up (9 000 against 12 500), so any suggestion can only come from the reference fallback.
    await world.invoice(invoice_number=invoice_number, **SENT)
    return await matches_for(session, company, make_transaction(amount=9000, description=description, merchant_name=None, reference=None))

  @pytest.mark.parametrize(
    ("description", "invoice_number"),
    [
      pytest.param("Inbetalning 2026-10-11", "1011", id="an ISO date"),
      pytest.param("BG inbet 261011", "1011", id="a compact date"),
      pytest.param("Inbetalning 12 345,00 kr", "2345", id="an amount with a thousands separator"),
      pytest.param("Belopp 31 011,00", "1011", id="an amount with ore"),
      pytest.param(f"OCR {luhn.generate_ocr_reference('41011')}", "1011", id="the OCR of another invoice"),
      pytest.param("Insättning BG 5050-1055", "5010", id="a bankgiro number"),
    ],
  )
  async def test_does_not_read_invoice_digits_inside_other_numbers(
    self, session: AsyncSession, company: UUID, world: World, description: str, invoice_number: str
  ) -> None:
    assert await self._suggest_for(session, company, world, description, invoice_number) == []

  async def test_still_reads_a_reference_the_bank_text_states_on_its_own(self, session: AsyncSession, company: UUID, world: World) -> None:
    result = await self._suggest_for(session, company, world, "Faktura 1011", "1011")
    assert [m["confidence"] for m in result] == [0.85]
    assert "banktexten" in result[0]["matchReason"]

  async def test_still_reads_the_printed_ocr_when_the_bank_wrote_it_in_groups(self, session: AsyncSession, company: UUID, world: World) -> None:
    result = await self._suggest_for(session, company, world, "BG inbet 2024 0016", "F-2024001")
    assert [m["confidence"] for m in result] == [0.85]

  async def test_still_reads_an_invoice_number_whose_series_prefix_carries_digits_and_a_dash(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    result = await self._suggest_for(session, company, world, "Faktura 2026-001", "2026-001")
    assert [m["confidence"] for m in result] == [0.85]


# ============================================================
# bestInvoiceMatch
# ============================================================


@pytest.mark.asyncio
class TestBestInvoiceMatch:
  async def test_returns_the_highest_confidence_match_above_min_confidence(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(customer="Different", **SENT)
    result = await best_for(session, company, make_transaction(amount=12500, description="Unrelated", merchant_name=None, reference=None))
    assert result is not None
    assert result["confidence"] == 0.80

  async def test_returns_null_when_the_best_match_is_below_min_confidence(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(customer="Different", **SENT)
    tx = make_transaction(amount=12500, description="Unrelated", merchant_name=None, reference=None)
    assert await best_for(session, company, tx, 0.90) is None

  async def test_defaults_min_confidence_to_0_80(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(customer="Different", **SENT)
    tx = make_transaction(amount=12500, description="Unrelated", merchant_name=None, reference=None)
    assert await best_for(session, company, tx) is not None
    # The service door the banking callers use answers the same match.
    assert await invoices_service.get_best_invoice_match(session, company, tx) is not None


# ============================================================
# loadInvoiceMatchPool: paid-voucher status-leak guard
# ============================================================


@pytest.mark.asyncio
class TestStatusLeakGuard:
  async def test_excludes_a_sent_invoice_that_already_has_a_payment_voucher(self, session: AsyncSession, company: UUID, world: World) -> None:
    leaked = await world.invoice(customer="Acme AB", **{**SENT, "total": Decimal(1000), "remaining_amount": Decimal(1000)})
    await world.paid_by_voucher(leaked)
    assert await matches_for(session, company, make_transaction(amount=1000, description="Acme payment", reference=None)) == []

  async def test_keeps_a_partially_paid_invoice_with_a_prior_payment_voucher(self, session: AsyncSession, company: UUID, world: World) -> None:
    partial = await world.invoice(customer="Acme AB", total=Decimal(1000), status="partially_paid", remaining_amount=Decimal(400), currency="SEK")
    await world.paid_by_voucher(partial)
    result = await matches_for(session, company, make_transaction(amount=400, description="Acme partial", reference=None))
    assert len(result) == 1
    assert result[0]["invoice"]["id"] == partial

  async def test_passes_sent_invoices_through_when_no_payment_rows_exist(self, session: AsyncSession, company: UUID, world: World) -> None:
    clean = await world.invoice(customer="Acme AB", **{**SENT, "total": Decimal(1000), "remaining_amount": Decimal(1000)})
    result = await matches_for(session, company, make_transaction(amount=1000, description="Acme payment", reference=None))
    assert len(result) == 1
    assert result[0]["invoice"]["id"] == clean


# ============================================================
# matchInvoiceCandidates: unconverted foreign-currency invoices
# ============================================================


def _unrelated(**overrides: Any) -> dict[str, Any]:
  return make_transaction(**{"description": "Unrelated", "merchant_name": None, "reference": None, **overrides})


@pytest.mark.asyncio
class TestUnconvertedFxExclusions:
  async def test_reports_no_exclusions_for_an_ordinary_sek_match(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(customer="Different", **SENT)
    result = await candidates_for(session, company, _unrelated(amount=12500))
    assert len(result["matches"]) == 1
    assert result["matches"][0]["confidence"] == 0.80
    assert result["unconvertedFxCount"] == 0
    assert result["unconvertedFxInvoices"] == []

  async def test_still_matches_a_eur_invoice_with_a_stored_sek_conversion(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(
      customer="Different",
      total=Decimal(1000),
      remaining_amount=Decimal(1000),
      status="sent",
      currency="EUR",
      total_sek=Decimal(12500),
      exchange_rate=Decimal("12.5"),
    )
    result = await candidates_for(session, company, _unrelated(amount=12500, currency="SEK"))
    assert len(result["matches"]) == 1
    assert result["matches"][0]["confidence"] == 0.80
    assert result["unconvertedFxCount"] == 0

  async def test_excludes_a_eur_invoice_with_no_sek_conversion_and_reports_it(self, session: AsyncSession, company: UUID, world: World) -> None:
    invoice_id = await world.invoice(
      invoice_number="F-2024099",
      customer="Different",
      total=Decimal(1000),
      remaining_amount=Decimal(1000),
      status="sent",
      currency="EUR",
      total_sek=None,
      exchange_rate=None,
    )
    result = await candidates_for(session, company, _unrelated(amount=12500, currency="SEK"))
    assert result["matches"] == []
    assert result["unconvertedFxCount"] == 1
    assert result["unconvertedFxInvoices"] == [{"invoiceId": invoice_id, "invoiceNumber": "F-2024099", "currency": "EUR", "reason": "unconverted_fx"}]

  async def test_a_sek_invoice_against_a_foreign_bank_row_is_not_an_fx_exclusion(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(customer="Different", **SENT)
    result = await candidates_for(session, company, _unrelated(amount=12500, currency="EUR"))
    assert result["matches"] == []
    assert result["unconvertedFxCount"] == 0

  async def _zero_conversion(self, world: World) -> str:
    return await world.invoice(customer="Different", total=Decimal(1000), remaining_amount=Decimal(1000), status="sent", currency="EUR", total_sek=Decimal(0))

  async def test_never_matches_the_raw_foreign_total_when_the_stored_conversion_is_zero(self, session: AsyncSession, company: UUID, world: World) -> None:
    await self._zero_conversion(world)
    assert await matches_for(session, company, _unrelated(amount=1000, currency="SEK")) == []

  async def test_reports_the_zero_conversion_invoice_as_an_fx_exclusion(self, session: AsyncSession, company: UUID, world: World) -> None:
    invoice_id = await self._zero_conversion(world)
    result = await candidates_for(session, company, _unrelated(amount=1000, currency="SEK"))
    assert result["unconvertedFxCount"] == 1
    assert result["unconvertedFxInvoices"][0]["invoiceId"] == invoice_id


# ============================================================
# matchInvoiceCandidates: currency normalization
# ============================================================


@pytest.mark.asyncio
class TestCurrencyNormalization:
  async def test_matches_a_legacy_null_currency_invoice_against_a_sek_bank_row(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(customer="Different", total=Decimal(12500), remaining_amount=Decimal(12500), status="sent", currency=None, total_sek=Decimal(0))
    result = await candidates_for(session, company, _unrelated(amount=12500, currency="SEK"))
    assert len(result["matches"]) == 1
    assert result["matches"][0]["confidence"] == 0.80
    assert result["unconvertedFxCount"] == 0
    assert result["unconvertedFxInvoices"] == []

  async def test_compares_currency_codes_case_insensitively(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(customer="Different", total=Decimal(12500), remaining_amount=Decimal(12500), status="sent", currency="sek")
    result = await candidates_for(session, company, _unrelated(amount=12500, currency="SEK"))
    assert len(result["matches"]) == 1
    assert result["unconvertedFxCount"] == 0

  async def test_never_reports_a_null_currency_invoice_as_an_fx_exclusion(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(customer="Different", total=Decimal(999), remaining_amount=Decimal(999), status="sent", currency=None, total_sek=Decimal(0))
    result = await candidates_for(session, company, _unrelated(amount=12500, currency="SEK"))
    assert result["matches"] == []
    assert result["unconvertedFxCount"] == 0
    assert result["unconvertedFxInvoices"] == []

  async def test_falls_back_to_the_stored_exchange_rate_when_total_sek_was_never_written(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.invoice(
      customer="Different",
      total=Decimal(1000),
      remaining_amount=Decimal(1000),
      status="sent",
      currency="EUR",
      total_sek=Decimal(0),
      exchange_rate=Decimal("11.5"),
    )
    result = await candidates_for(session, company, _unrelated(amount=11500, currency="SEK"))
    assert len(result["matches"]) == 1
    assert result["matches"][0]["confidence"] == 0.80
    assert result["unconvertedFxCount"] == 0
