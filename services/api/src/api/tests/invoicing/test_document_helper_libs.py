"""Ports of src/lib/invoices/__tests__/rounding.test.ts (21, at head in src/lib/bookkeeping), customer-greeting-name.test.ts (6),
ocr-reference.test.ts (6), build-credit-note.test.ts (7), build-credit-note-item.test.ts (6) and
email-recipients.test.ts (10): the pure helpers preview-email ported early."""

from decimal import Decimal
from typing import Any

from api.invoices.build_credit_note import build_credit_note_fields, build_credit_note_item, credit_note_number, credit_note_original_reference, credited_amount
from api.invoices.email_recipients import (
  customer_greeting_name,
  exceeds_invoice_email_recipient_limit,
  find_additional_invoice_recipient_collisions,
  invoice_email_recipient_count,
  parse_invoice_recipient_text,
  resolve_invoice_email_recipients,
  resolve_invoice_reply_to,
)
from api.invoices.payment_rows import (
  InvoicePaymentReference,
  invoice_ocr_reference,
  invoice_payment_reference,
  invoice_prints_bankgiro,
  invoice_prints_plusgiro,
  invoice_shows_ocr_reference,
)
from api.invoices.rounding import get_amount_to_pay, get_display_total, has_ore_to_round


def inv(total: Any, currency: str = "SEK", **extra: Any) -> dict[str, Any]:
  return {"total": total, "currency": currency, **extra}


def co(ore_rounding: bool) -> dict[str, Any]:
  return {"ore_rounding": ore_rounding}


# ── rounding.ts ──


class TestGetDisplayTotal:
  def test_rounds_sek_with_rounding_enabled_and_a_non_integer_total(self) -> None:
    r = get_display_total(inv(1234.56), co(True))
    assert (r["applies"], r["displayed"], r["rounding_delta"]) == (True, 1235, Decimal("0.44"))

  def test_rounds_down_when_fractional_part_lt_0_5(self) -> None:
    r = get_display_total(inv(1234.4), co(True))
    assert (r["applies"], r["displayed"], r["rounding_delta"]) == (True, 1234, Decimal("-0.4"))

  def test_rounds_a_credit_note_half_krona_away_from_zero_mirroring_its_invoice(self) -> None:
    invoice = get_display_total(inv(18562.5), co(True))
    credit = get_display_total(inv(-18562.5), co(True))
    assert invoice["displayed"] == 18563
    assert credit["displayed"] == -18563
    assert credit["rounding_delta"] == Decimal("-0.5")
    assert credit["displayed"] == -invoice["displayed"]

  def test_rounds_other_negative_totals_to_the_nearest_krona(self) -> None:
    assert get_display_total(inv(-1234.4), co(True))["displayed"] == -1234
    assert get_display_total(inv(-1234.6), co(True))["displayed"] == -1235

  def test_does_not_apply_when_setting_is_disabled(self) -> None:
    r = get_display_total(inv(1234.56), co(False))
    assert (r["applies"], r["displayed"], r["rounding_delta"]) == (False, Decimal("1234.56"), 0)

  def test_does_not_apply_for_non_sek_currencies(self) -> None:
    r = get_display_total(inv(1234.56, "EUR"), co(True))
    assert (r["applies"], r["displayed"]) == (False, Decimal("1234.56"))

  def test_does_not_apply_when_total_is_already_an_integer(self) -> None:
    r = get_display_total(inv(1235), co(True))
    assert (r["applies"], r["displayed"], r["rounding_delta"]) == (False, 1235, 0)

  def test_treats_missing_company_settings_as_default_on(self) -> None:
    r = get_display_total(inv(99.99), None)
    assert (r["applies"], r["displayed"]) == (True, 100)

  def test_per_invoice_flag_true_wins_over_a_disabled_company_setting(self) -> None:
    r = get_display_total(inv(99.99, ore_rounding=True), co(False))
    assert (r["applies"], r["displayed"]) == (True, 100)

  def test_per_invoice_flag_false_wins_over_an_enabled_company_setting(self) -> None:
    r = get_display_total(inv(99.99, ore_rounding=False), co(True))
    assert (r["applies"], r["displayed"]) == (False, Decimal("99.99"))

  def test_null_per_invoice_flag_falls_back_to_the_company_setting(self) -> None:
    r = get_display_total(inv(99.99, ore_rounding=None), co(True))
    assert (r["applies"], r["displayed"]) == (True, 100)

  def test_null_per_invoice_flag_with_company_off_resolves_to_off(self) -> None:
    r = get_display_total(inv(99.99, ore_rounding=None), co(False))
    assert (r["applies"], r["displayed"]) == (False, Decimal("99.99"))


class TestGetAmountToPay:
  def test_equals_the_rounded_display_total_when_there_is_no_deduction(self) -> None:
    r = get_amount_to_pay(inv(1234.56), co(True))
    assert (r.to_pay, r.deduction_applies, r.rounding["applies"], r.rounding["rounding_delta"]) == (1235, False, True, Decimal("0.44"))

  def test_subtracts_the_rot_rut_deduction_from_the_rounded_total(self) -> None:
    r = get_amount_to_pay(inv(1234.56, deduction_total=500), co(True))
    assert (r.deduction_applies, r.to_pay) == (True, 735)

  def test_subtracts_the_deduction_from_the_raw_total_when_rounding_is_off(self) -> None:
    r = get_amount_to_pay(inv(1234.56, deduction_total=500), co(False))
    assert (r.rounding["applies"], r.to_pay) == (False, Decimal("734.56"))

  def test_keeps_ore_precision_in_the_deduction_subtraction(self) -> None:
    assert get_amount_to_pay(inv(1234.56, deduction_total=166.67), co(True)).to_pay == Decimal("1068.33")

  def test_ignores_the_deduction_on_credit_notes(self) -> None:
    r = get_amount_to_pay(inv(-1234.56, deduction_total=500, credited_invoice_id="inv-1"), co(True))
    assert (r.deduction_applies, r.to_pay) == (False, -1235)

  def test_does_not_round_non_sek_invoices_but_still_applies_the_deduction(self) -> None:
    r = get_amount_to_pay(inv(1234.56, "EUR", deduction_total=100), co(True))
    assert (r.rounding["applies"], r.to_pay) == (False, Decimal("1134.56"))


# ── customer-greeting-name.ts ──


def customer(**overrides: Any) -> dict[str, Any]:
  """makeCustomer's greeting fields."""
  return {"name": "Test AB", "customer_type": "swedish_business", "contact_person": None, **overrides}


class TestCreditNotesAndOreToRound:
  def test_applies_no_deduction_to_a_credit_note_linked_or_imported_without_a_link(self) -> None:
    assert get_amount_to_pay(inv(-1000, credited_invoice_id="inv-0", deduction_total=300), co(True)).deduction_applies is False
    assert get_amount_to_pay(inv(-1000, deduction_total=300), co(True)).deduction_applies is False

  def test_a_kronor_total_with_ore_of_an_invoice_or_a_credit_note_and_a_numeric_string(self) -> None:
    for document in ({"currency": "SEK", "total": 999.75}, {"currency": None, "total": -999.75}, {"currency": "sek", "total": "1000.40"}):
      assert has_ore_to_round(document) is True, document

  def test_not_a_whole_krona_total_a_foreign_currency_or_a_row_without_its_total(self) -> None:
    for document in (
      {"currency": "SEK", "total": 1000},
      {"currency": "SEK", "total": 1000.001},
      {"currency": "EUR", "total": 999.75},
      {"currency": "SEK", "total": None},
      {"currency": "SEK"},
    ):
      assert has_ore_to_round(document) is False, document


class TestCustomerGreetingName:
  def test_uses_the_contact_person_first_name_when_one_is_set(self) -> None:
    assert customer_greeting_name(customer(name="Exempel Bygg AB", contact_person="Anna Svensson")) == "Anna"

  def test_never_truncates_a_company_name_to_its_first_word(self) -> None:
    assert customer_greeting_name(customer(name="Exempel Bygg AB")) == "Exempel Bygg AB"

  def test_greets_a_private_individual_by_first_name(self) -> None:
    assert customer_greeting_name(customer(name="Erik Andersson", customer_type="individual")) == "Erik"

  def test_keeps_hyphenated_first_names_reads_surname_first_forms_and_drops_trailing_separators(self) -> None:
    assert customer_greeting_name(customer(contact_person="Anna-Karin Berg")) == "Anna-Karin"
    assert customer_greeting_name(customer(contact_person="Svensson, Anna")) == "Anna"
    assert customer_greeting_name(customer(contact_person="Svensson, Anna Karin")) == "Anna"
    assert customer_greeting_name(customer(contact_person="  Anna   Svensson, VD ")) == "Anna"
    assert customer_greeting_name(customer(contact_person="Anna,")) == "Anna"

  def test_ignores_a_whitespace_only_contact_person(self) -> None:
    assert customer_greeting_name(customer(name="Acme AB", contact_person="   ")) == "Acme AB"

  def test_returns_an_empty_string_when_there_is_nothing_to_greet_by(self) -> None:
    assert customer_greeting_name(customer(name="", customer_type="individual")) == ""


# ── ocr-reference.ts ──


class TestInvoiceShowsOcrReference:
  def test_shows_the_ocr_only_for_swedish_invoices_paid_to_a_bankgiro_or_plusgiro(self) -> None:
    assert invoice_shows_ocr_reference({"invoice_show_ocr": True, "bankgiro": "123-4567", "plusgiro": None}, "sv") is True
    assert invoice_shows_ocr_reference({"invoice_show_ocr": True, "bankgiro": None, "plusgiro": "12 34 56-7"}, "sv") is True
    assert invoice_shows_ocr_reference({"invoice_show_ocr": True, "bankgiro": None, "plusgiro": None}, "sv") is False
    assert invoice_shows_ocr_reference({"invoice_show_ocr": True, "bankgiro": "123-4567", "plusgiro": None}, "en") is False

  def test_defaults_to_on_when_the_setting_was_never_written_and_honours_an_explicit_off(self) -> None:
    assert invoice_shows_ocr_reference({"bankgiro": "123-4567", "plusgiro": None}, "sv") is True
    assert invoice_shows_ocr_reference({"invoice_show_ocr": False, "bankgiro": "123-4567", "plusgiro": None}, "sv") is False

  def test_needs_a_giro_the_invoice_prints(self) -> None:
    assert invoice_shows_ocr_reference({"bankgiro": "123-4567", "plusgiro": None, "invoice_show_bankgiro": False}, "sv") is False
    assert invoice_shows_ocr_reference({"bankgiro": None, "plusgiro": "12 34 56-7", "invoice_show_plusgiro": False}, "sv") is False
    assert (
      invoice_shows_ocr_reference({"bankgiro": "123-4567", "plusgiro": "12 34 56-7", "invoice_show_bankgiro": False, "invoice_show_plusgiro": False}, "sv")
      is False
    )

  def test_keeps_the_ocr_when_one_giro_is_hidden_and_the_other_prints(self) -> None:
    assert invoice_shows_ocr_reference({"bankgiro": "123-4567", "plusgiro": "12 34 56-7", "invoice_show_bankgiro": False}, "sv") is True
    assert invoice_shows_ocr_reference({"bankgiro": "123-4567", "plusgiro": "12 34 56-7", "invoice_show_plusgiro": False}, "sv") is True

  def test_does_not_count_a_blank_giro_as_printed(self) -> None:
    assert invoice_shows_ocr_reference({"bankgiro": "   ", "plusgiro": None}, "sv") is False


class TestInvoicePaymentReference:
  """crm#1886: the one choice between the OCR reference and the invoice number, read by the PDF, the mails, the QR, the
  mailbox and the API field."""

  GIRO: dict[str, Any] = {"bankgiro": "5050-1055", "plusgiro": None}

  def test_is_the_digits_of_the_number_plus_a_luhn_check_digit_when_the_invoice_shows_an_ocr(self) -> None:
    assert invoice_payment_reference(self.GIRO, "0073", "sv") == InvoicePaymentReference("ocr", "00737")
    # Letters and separators are not part of an OCR reference.
    assert invoice_payment_reference(self.GIRO, "F-2026-0042", "sv") == InvoicePaymentReference("ocr", "202600425")
    assert invoice_payment_reference(self.GIRO, " 1042 ", "sv") == InvoicePaymentReference("ocr", "10421")

  def test_carries_bankgirots_length_digit_before_the_check_digit_when_the_company_prints_one(self) -> None:
    with_length = {**self.GIRO, "invoice_ocr_length_digit": True}
    # 1042: six digits in all, so length digit 6, then the check digit over 10426.
    assert invoice_payment_reference(with_length, "1042", "sv") == InvoicePaymentReference("ocr", "104265")
    assert invoice_payment_reference(with_length, "F-2026-0042", "sv") == InvoicePaymentReference("ocr", "2026004206")
    # Off, null and never written all print the plain form.
    assert invoice_payment_reference({**self.GIRO, "invoice_ocr_length_digit": False}, "1042", "sv").reference == "10421"
    assert invoice_payment_reference({**self.GIRO, "invoice_ocr_length_digit": None}, "1042", "sv").reference == "10421"

  def test_leaves_the_invoice_number_alone_when_no_ocr_is_shown_whatever_the_ocr_form(self) -> None:
    with_length = {**self.GIRO, "invoice_ocr_length_digit": True}
    assert invoice_payment_reference(with_length, "1042", "en") == InvoicePaymentReference("invoice_number", "1042")
    assert invoice_payment_reference({**with_length, "invoice_show_ocr": False}, "1042", "sv") == InvoicePaymentReference("invoice_number", "1042")

  def test_is_the_invoice_number_as_it_is_when_no_ocr_is_shown(self) -> None:
    assert invoice_payment_reference({}, "F-2026-0042", "sv") == InvoicePaymentReference("invoice_number", "F-2026-0042")
    assert invoice_payment_reference(self.GIRO, "F-2026-0042", "en") == InvoicePaymentReference("invoice_number", "F-2026-0042")
    assert invoice_payment_reference({**self.GIRO, "invoice_show_ocr": False}, "1042", "sv") == InvoicePaymentReference("invoice_number", "1042")
    assert invoice_payment_reference({**self.GIRO, "invoice_show_bankgiro": False}, "1042", "sv") == InvoicePaymentReference("invoice_number", "1042")

  def test_says_which_kind_the_invoice_will_carry_before_it_has_a_number_with_no_reference_yet(self) -> None:
    assert invoice_payment_reference(self.GIRO, None, "sv") == InvoicePaymentReference("ocr", None)
    assert invoice_payment_reference(self.GIRO, "   ", "sv") == InvoicePaymentReference("ocr", None)
    assert invoice_payment_reference({}, None, "sv") == InvoicePaymentReference("invoice_number", None)


class TestInvoiceOcrReference:
  def test_is_the_number_and_its_check_digit_with_the_length_digit_between_them_when_switched_on(self) -> None:
    assert invoice_ocr_reference({}, "1042") == "10421"
    assert invoice_ocr_reference({"invoice_ocr_length_digit": False}, "1042") == "10421"
    assert invoice_ocr_reference({"invoice_ocr_length_digit": True}, "1042") == "104265"
    # The length digit is the whole reference's length modulo 10: ten digits give 0.
    assert invoice_ocr_reference({"invoice_ocr_length_digit": True}, "20260042") == "2026004206"

  def test_keeps_the_plain_form_for_a_number_the_length_digit_form_cannot_carry(self) -> None:
    # 24 digits: the plain reference is 25 digits, and a length digit would make 26.
    number = "123456789012345678901234"
    assert invoice_ocr_reference({"invoice_ocr_length_digit": True}, number) == invoice_ocr_reference({}, number)
    assert len(invoice_ocr_reference({"invoice_ocr_length_digit": True}, number)) == 25


class TestInvoicePrintsGiro:
  def test_prints_a_set_giro_unless_the_company_hid_it_unset_flags_default_to_shown(self) -> None:
    assert invoice_prints_bankgiro({"bankgiro": "123-4567"}) is True
    assert invoice_prints_bankgiro({"bankgiro": "123-4567", "invoice_show_bankgiro": None}) is True
    assert invoice_prints_bankgiro({"bankgiro": "123-4567", "invoice_show_bankgiro": False}) is False
    assert invoice_prints_bankgiro({"bankgiro": None}) is False
    assert invoice_prints_plusgiro({"plusgiro": "12 34 56-7"}) is True
    assert invoice_prints_plusgiro({"plusgiro": "12 34 56-7", "invoice_show_plusgiro": False}) is False
    assert invoice_prints_plusgiro({"plusgiro": ""}) is False


# ── build-credit-note.ts / build-credit-note-item.ts ──


class TestCreditNoteOriginalReference:
  def test_is_the_invoice_number_or_the_external_number_of_a_self_billed_original(self) -> None:
    assert credit_note_original_reference({"invoice_number": "1043", "external_invoice_number": None}) == "1043"
    assert credit_note_original_reference({"invoice_number": None, "external_invoice_number": "SB-7"}) == "SB-7"
    assert credit_note_original_reference({"invoice_number": None, "external_invoice_number": None}) is None


class TestCreditNoteNumber:
  def test_is_deterministic_so_a_retry_reuses_it(self) -> None:
    assert credit_note_number("1043") == "KR-1043"


ORIGINAL: dict[str, Any] = {
  "id": "orig-1",
  "customer_id": "cust-1",
  "invoice_number": "1043",
  "currency": "EUR",
  "exchange_rate": 11.02,
  "exchange_rate_date": "2026-09-30",
  "delivery_date": None,
  "subtotal": 4200,
  "subtotal_sek": 46284,
  "vat_amount": 0,
  "vat_amount_sek": 0,
  "total": 4200,
  "total_sek": 46284,
  "vat_treatment": "reverse_charge",
  "vat_rate": 25,
  "moms_ruta": "39",
  "reverse_charge_text": "Omvänd skattskyldighet",
  "deduction_total": 0,
  "your_reference": "Mette",
  "our_reference": "Anna",
  "payment_details": {"iban": "SE4550000000058398257466"},
  "default_dimensions": {"6": "P001"},
}


class TestBuildCreditNoteFields:
  def test_negates_the_amounts_and_keeps_the_vat_references_payee_and_rate_of_the_original(self) -> None:
    fields = build_credit_note_fields(ORIGINAL, original_reference="1043", reason=None, today="2026-10-05")
    expected = {
      "customer_id": "cust-1",
      "credited_invoice_id": "orig-1",
      "invoice_date": "2026-10-05",
      "due_date": "2026-10-05",
      "currency": "EUR",
      "exchange_rate": 11.02,
      "subtotal": -4200,
      "subtotal_sek": -46284,
      "total": -4200,
      "total_sek": -46284,
      "vat_treatment": "reverse_charge",
      "moms_ruta": "39",
      "reverse_charge_text": "Omvänd skattskyldighet",
      "your_reference": "Mette",
      "our_reference": "Anna",
      "payment_details": {"iban": "SE4550000000058398257466"},
      "default_dimensions": {"6": "P001"},
    }
    assert {k: fields[k] for k in expected} == expected

  def test_keeps_the_deduction_a_positive_magnitude(self) -> None:
    rot = {**ORIGINAL, "currency": "SEK", "deduction_total": 6750}
    assert build_credit_note_fields(rot, original_reference="1043", reason=None, today="2026-10-05")["deduction_total"] == 6750

  def test_prints_the_reason_as_the_note_else_the_reference_to_the_original(self) -> None:
    assert build_credit_note_fields(ORIGINAL, original_reference="1043", reason="Fel antal timmar.", today="2026-10-05")["notes"] == "Fel antal timmar."
    assert build_credit_note_fields(ORIGINAL, original_reference="1043", reason=None, today="2026-10-05")["notes"] == "Krediterar faktura 1043"

  def test_carries_the_originals_own_oresavrundning_choice_so_both_print_the_same_amount(self) -> None:
    # crm#1480: the credit note left ore_rounding out, so it inherited the company setting.
    def fields(ore_rounding: bool) -> dict[str, Any]:
      original = {**ORIGINAL, "currency": "SEK", "total": 4.38, "ore_rounding": ore_rounding}
      return build_credit_note_fields(original, original_reference="1043", reason=None, today="2026-10-05")

    unrounded = fields(False)
    assert unrounded["ore_rounding"] is False
    # Company on, invoice off: the credit note prints -4,38, as the invoice printed 4,38.
    assert get_amount_to_pay(unrounded, {"ore_rounding": True}).to_pay == Decimal("-4.38")
    rounded = fields(True)
    assert rounded["ore_rounding"] is True
    # Company off, invoice on: -4,00, never more than the invoice asked for.
    assert get_amount_to_pay(rounded, {"ore_rounding": False}).to_pay == -4

  def test_leaves_an_original_without_its_own_choice_without_one(self) -> None:
    fields = build_credit_note_fields({**ORIGINAL, "ore_rounding": None}, original_reference="1043", reason=None, today="2026-10-05")
    assert fields["ore_rounding"] is None


def item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "invoice-1",
    "sort_order": 0,
    "description": "Arbete",
    "quantity": 2,
    "unit": "tim",
    "unit_price": 1000,
    "line_total": 2000,
    "vat_rate": 25,
    "vat_amount": 500,
    "created_at": "2026-07-14T00:00:00Z",
    **overrides,
  }


class TestBuildCreditNoteItem:
  def test_negates_amounts_keeps_the_deduction_magnitude_positive_and_preserves_metadata(self) -> None:
    result = build_credit_note_item(
      "credit-1",
      item(
        deduction_type="rot",
        deduction_amount=600,
        labor_hours=2,
        work_type="BYGG",
        housing_designation="Test 1:2",
        revenue_account="3041",
        accrual_period_start="2026-07-01",
        accrual_period_end="2026-12-31",
        accrual_balance_account="2970",
        dimensions={"6": "P001"},
      ),
    )
    expected = {
      "invoice_id": "credit-1",
      "quantity": -2,
      "line_total": -2000,
      "vat_amount": -500,
      "deduction_type": "rot",
      "deduction_amount": 600,
      "labor_hours": 2,
      "work_type": "BYGG",
      "housing_designation": "Test 1:2",
      "revenue_account": "3041",
      "accrual_period_start": "2026-07-01",
      "accrual_period_end": "2026-12-31",
      "accrual_balance_account": "2970",
      "dimensions": {"6": "P001"},
    }
    assert {k: result[k] for k in expected} == expected

  def test_prints_the_article_number_the_original_printed(self) -> None:
    result = build_credit_note_item("credit-1", item(article_id="art-1", article_number="A-100"))
    assert (result["article_id"], result["article_number"]) == ("art-1", "A-100")
    assert build_credit_note_item("credit-1", item())["article_number"] is None

  def test_carries_discount_percent_so_the_kreditfaktura_face_arithmetic_multiplies_out(self) -> None:
    result = build_credit_note_item("credit-1", item(discount_percent=10, line_total=1800, vat_amount=450))
    assert {k: result[k] for k in ("quantity", "discount_percent", "line_total", "vat_amount")} == {
      "quantity": -2,
      "discount_percent": 10,
      "line_total": -1800,
      "vat_amount": -450,
    }
    assert build_credit_note_item("credit-1", item())["discount_percent"] == 0

  def test_turns_a_rabatt_row_around_it_comes_back_positive_the_face_arithmetic_intact(self) -> None:
    def credited(**row: Any) -> tuple[Any, ...]:
      result = build_credit_note_item("credit-1", item(**row, line_total=-100, vat_amount=-25))
      return tuple(result[k] for k in ("quantity", "unit_price", "line_total", "vat_amount"))

    # A rabatt keyed as a negative price: 1 x -100. The same rabatt keyed as a negative quantity: -1 x 100.
    assert credited(quantity=1, unit_price=-100) == (-1, -100, 100, 25)
    assert credited(quantity=-1, unit_price=100) == (1, 100, 100, 25)

  def test_writes_rows_that_add_up_to_the_credit_note_header(self) -> None:
    items = [
      item(quantity=1, unit_price=1000, line_total=1000, vat_amount=250),
      item(id="item-2", description="Rabatt", quantity=1, unit_price=-100, line_total=-100, vat_amount=-25),
    ]
    original = {"id": "invoice-1", "subtotal": 900, "vat_amount": 225, "total": 1125, "items": items}
    header = build_credit_note_fields(original, original_reference="F-1", reason=None, today="2026-10-19")
    rows = [build_credit_note_item("credit-1", row) for row in items]

    assert (header["subtotal"], header["vat_amount"], header["total"]) == (-900, -225, -1125)
    assert sum(row["line_total"] for row in rows) == header["subtotal"]
    assert sum(row["vat_amount"] for row in rows) == header["vat_amount"]

  def test_never_writes_minus_0_for_a_zero_or_missing_amount(self) -> None:
    result = build_credit_note_item("credit-1", item(line_type="text", quantity=0, line_total=0, vat_amount=None))
    for value in (result["quantity"], result["line_total"], result["vat_amount"], credited_amount(None)):
      assert value == 0
      assert not value.is_signed()


# ── email-recipients.ts ──


class TestResolveInvoiceEmailRecipients:
  def test_sends_no_fixed_copy_when_the_company_list_is_null_or_empty(self) -> None:
    assert resolve_invoice_email_recipients(to="customer@example.test", configured_cc=None)["cc"] == []
    assert resolve_invoice_email_recipients(to="customer@example.test", configured_cc=[])["cc"] == []

  def test_merges_fixed_and_per_send_recipients_with_deterministic_precedence(self) -> None:
    assert resolve_invoice_email_recipients(
      to="customer@example.test",
      configured_cc=["finance@example.test", "CUSTOMER@example.test"],
      configured_bcc=["archive@example.test", "finance@example.test"],
      additional_cc=["handler@example.test", "Finance@example.test"],
      additional_bcc=["director@example.test", "archive@example.test"],
    ) == {
      "to": ["customer@example.test"],
      "cc": ["finance@example.test", "handler@example.test"],
      "bcc": ["archive@example.test", "director@example.test"],
    }

  def test_merges_customer_specific_recipients_between_company_settings_and_per_send_additions(self) -> None:
    assert resolve_invoice_email_recipients(
      to="customer@example.test",
      configured_cc=["company-copy@example.test"],
      configured_bcc=["company-archive@example.test"],
      customer_cc=["customer-copy@example.test", "COMPANY-COPY@example.test"],
      customer_bcc=["customer-archive@example.test", "customer-copy@example.test"],
      additional_cc=["case-owner@example.test"],
      additional_bcc=["audit@example.test"],
    ) == {
      "to": ["customer@example.test"],
      "cc": ["company-copy@example.test", "customer-copy@example.test", "case-owner@example.test"],
      "bcc": ["company-archive@example.test", "customer-archive@example.test", "audit@example.test"],
    }

  def test_counts_the_final_de_duplicated_to_cc_and_bcc_recipients(self) -> None:
    at_limit = resolve_invoice_email_recipients(to="customer@example.test", configured_cc=[f"copy-{i}@example.test" for i in range(19)])
    assert invoice_email_recipient_count(at_limit) == 20
    assert exceeds_invoice_email_recipient_limit(at_limit) is False
    over = resolve_invoice_email_recipients(to="customer@example.test", configured_cc=at_limit["cc"], additional_bcc=["archive@example.test"])
    assert invoice_email_recipient_count(over) == 21
    assert exceeds_invoice_email_recipient_limit(over) is True

  def test_trims_and_de_duplicates_address_text(self) -> None:
    assert parse_invoice_recipient_text(" finance@example.test,\nDIRECTOR@example.test; finance@example.test ") == [
      "finance@example.test",
      "DIRECTOR@example.test",
    ]

  def test_reports_per_send_collisions_instead_of_silently_changing_recipient_precedence(self) -> None:
    assert find_additional_invoice_recipient_collisions(
      to="customer@example.test",
      configured_cc=["finance@example.test"],
      configured_bcc=["archive@example.test"],
      additional_cc=["CUSTOMER@example.test", "case-owner@example.test"],
      additional_bcc=["finance@example.test", "case-owner@example.test"],
    ) == [
      {"address": "CUSTOMER@example.test", "field": "additional_cc", "conflicts_with": "to"},
      {"address": "finance@example.test", "field": "additional_bcc", "conflicts_with": "configured_cc"},
      {"address": "case-owner@example.test", "field": "additional_bcc", "conflicts_with": "additional_cc"},
    ]

  def test_reports_collisions_with_customer_specific_recipients(self) -> None:
    assert find_additional_invoice_recipient_collisions(
      to="customer@example.test",
      customer_cc=["finance@example.test"],
      customer_bcc=["archive@example.test"],
      additional_cc=["ARCHIVE@example.test"],
      additional_bcc=["FINANCE@example.test"],
    ) == [
      {"address": "ARCHIVE@example.test", "field": "additional_cc", "conflicts_with": "customer_bcc"},
      {"address": "FINANCE@example.test", "field": "additional_bcc", "conflicts_with": "customer_cc"},
    ]


class TestResolveInvoiceReplyTo:
  def test_prefers_the_configured_reply_address_then_the_company_email_then_the_sender(self) -> None:
    assert resolve_invoice_reply_to({"invoice_email_reply_to": "svar@example.test", "email": "info@example.test"}, "anna@example.test") == "svar@example.test"
    assert resolve_invoice_reply_to({"invoice_email_reply_to": None, "email": "info@example.test"}, "anna@example.test") == "info@example.test"
    assert resolve_invoice_reply_to({"invoice_email_reply_to": None, "email": None}, "anna@example.test") == "anna@example.test"

  def test_returns_none_when_nothing_resolves_so_the_templates_drop_the_reply_line(self) -> None:
    assert resolve_invoice_reply_to({"invoice_email_reply_to": None, "email": None}) is None
    assert resolve_invoice_reply_to({"invoice_email_reply_to": "", "email": "   "}, None) is None

  def test_skips_malformed_candidates_instead_of_sending_a_broken_header(self) -> None:
    assert resolve_invoice_reply_to({"invoice_email_reply_to": "not-an-address", "email": " info@example.test "}) == "info@example.test"
