"""Ports of src/lib/invoices/__tests__/ocr-keys.test.ts (18), duplicate-payment-guard.test.ts (14),
duplicate-guard-currency.test.ts (18) and apply-invoice-payment.test.ts (27): the pure libs mark-paid ported early.

purchasing's luhn.ts generateOcrReference / validateOcrReference are stubs; the invoicing conftest fakes them with
their TS behavior.
"""

import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest
from api.invoices.apply_invoice_payment import (
  PAYMENT_OVERSHOOT_TOLERANCE,
  derive_customer_settlement_amount,
  paid_lines_ore_left,
  plan_invoice_payment,
  plan_invoice_payment_for_lines,
)
from api.invoices.duplicate_guard_currency import (
  currency_row_filter,
  invoice_amount_sek,
  magnitudes_within_tolerance,
  normalize_currency_code,
  plan_amount_sweeps,
  tolerance_band,
)
from api.invoices.duplicate_payment_guard import (
  COUNTERPARTY_NEEDLE_SHAPE,
  counterparty_needle,
  counterparty_search_terms,
  counterparty_sweep_logic,
  normalize_ocr_reference,
)
from api.invoices.ocr_keys import (
  MIN_REFERENCE_KEY_DIGITS,
  InvoiceReferenceForm,
  distinctive_reference_keys,
  invoice_reference_keys,
  invoices_named_by_reference,
  invoices_named_in_tiers,
)
from api.payment_files import service as luhn

PCT = 0.02


def ocr(number: str) -> str:
  return luhn.generate_ocr_reference(number)


# ── ocr-keys.ts ──


class TestInvoiceReferenceKeys:
  def test_returns_the_bare_digits_the_printed_ocr_and_the_length_digit_ocr(self) -> None:
    assert invoice_reference_keys("2026-0042") == [
      ("20260042", "invoice_number"),
      (ocr("2026-0042"), "ocr"),
      (luhn.generate_length_digit_ocr_reference("2026-0042"), "ocr_length"),
    ]

  def test_derives_the_ocr_key_from_the_same_generator_the_invoice_pdf_prints(self) -> None:
    key = invoice_reference_keys("F-2024001")[1]
    assert key.key == ocr("F-2024001")
    assert key.key == "20240016"

  def test_hands_every_caller_its_own_list(self) -> None:
    invoice_reference_keys("316").pop()
    assert [k.key for k in invoice_reference_keys("316")] == ["316", "3160", "31658"]

  def test_returns_nothing_for_an_invoice_number_with_no_digits(self) -> None:
    assert invoice_reference_keys("ABC") == []
    assert invoice_reference_keys(None) == []

  def test_does_not_emit_a_duplicate_key_when_the_ocr_generator_declines_the_number(self) -> None:
    too_long = "1" * 25
    assert invoice_reference_keys(too_long) == [(too_long, "invoice_number")]


class TestInvoicesNamedInTiers:
  def test_asks_the_weaker_tier_only_when_the_stronger_names_nothing(self) -> None:
    asked: list[Sequence[InvoiceReferenceForm]] = []

    def names(invoice: str, forms: Sequence[InvoiceReferenceForm]) -> bool:
      asked.append(forms)
      return invoice != "a" if "ocr_length" in forms else invoice == "a"

    assert invoices_named_in_tiers(["a", "b", "c"], names) == ["a"]
    assert all("ocr_length" not in forms for forms in asked)
    assert invoices_named_in_tiers(["a", "b", "c"], lambda invoice, forms: "ocr_length" in forms and invoice != "a") == ["b", "c"]
    assert invoices_named_in_tiers(["a"], lambda _invoice, _forms: False) == []


F42 = {"id": "f42", "invoice_number": "2026-0042"}
I316 = {"id": "i316", "invoice_number": "316"}


class TestInvoicesNamedByReference:
  @staticmethod
  def _ids(invoices: list[dict[str, Any]], references: str | list[str]) -> list[str]:
    return [row["id"] for row in invoices_named_by_reference(invoices, references)]

  def test_names_an_invoice_by_its_bare_number(self) -> None:
    assert self._ids([F42], "20260042") == ["f42"]

  def test_names_an_invoice_by_the_printed_ocr_with_its_check_digit(self) -> None:
    assert self._ids([F42], ocr("2026-0042")) == ["f42"]

  def test_names_an_invoice_by_bankgirots_length_digit_ocr(self) -> None:
    assert self._ids([I316], "31658") == ["i316"]

  def test_rejects_an_ocr_whose_check_digit_is_wrong_in_either_form(self) -> None:
    printed = ocr("2026-0042")
    assert self._ids([F42], printed[:-1] + str((int(printed[-1]) + 1) % 10)) == []
    assert self._ids([I316], "31659") == []

  def test_rejects_a_length_digit_ocr_whose_length_digit_is_wrong(self) -> None:
    # 3164 + Luhn 1: a valid OCR, but 4 is not its length of 5.
    assert self._ids([I316], "31641") == []

  def test_never_matches_a_part_of_a_reference_or_a_reference_with_digits_around_it(self) -> None:
    for reference in ("1658", "316580", "131658"):
      assert self._ids([I316], reference) == []

  def test_reads_the_length_digit_form_only_when_no_invoice_is_named_the_older_ways(self) -> None:
    assert self._ids([I316, {"id": "i31658", "invoice_number": "31658"}], "31658") == ["i31658"]
    # Several references at once: the older forms of any one outrank the length-digit form of another.
    assert self._ids([I316, F42], ["31658", "20260042"]) == ["f42"]
    assert self._ids([I316, F42], ["31658", "99999"]) == ["i316"]

  def test_keeps_the_order_of_the_invoices_it_was_given(self) -> None:
    assert self._ids([{"id": "twin", "invoice_number": "F-316"}, I316], "316") == ["twin", "i316"]

  def test_names_nothing_for_an_empty_reference_or_an_invoice_without_digits(self) -> None:
    assert self._ids([F42], "") == []
    assert self._ids([F42], []) == []
    assert self._ids([{"id": "none", "invoice_number": None}, {"id": "abc", "invoice_number": "ABC"}], "1") == []


class TestDistinctiveReferenceKeys:
  def test_keeps_every_form_when_the_invoice_number_is_long_enough_or_the_forms_asked_for(self) -> None:
    with_length = luhn.generate_length_digit_ocr_reference("2026-0042")
    assert distinctive_reference_keys("2026-0042") == ["20260042", ocr("2026-0042"), with_length]
    assert distinctive_reference_keys("2026-0042", ["invoice_number", "ocr"]) == ["20260042", ocr("2026-0042")]
    assert distinctive_reference_keys("2026-0042", ["ocr_length"]) == [with_length]

  def test_drops_keys_below_the_digit_floor_but_keeps_the_ocrs_that_clear_it(self) -> None:
    assert MIN_REFERENCE_KEY_DIGITS == 4
    assert distinctive_reference_keys("700") == ["7005", "70052"]

  def test_returns_nothing_when_no_form_clears_the_floor(self) -> None:
    assert [k.key for k in invoice_reference_keys("7")] == ["7", "75", "737"]
    assert distinctive_reference_keys("7") == []


# ── duplicate-payment-guard.ts ──


class TestNormalizeOcrReference:
  def test_keeps_only_digits_regardless_of_separators(self) -> None:
    assert normalize_ocr_reference("2026-0042") == "20260042"
    assert normalize_ocr_reference("2026 / 0042") == "20260042"

  def test_returns_an_empty_string_for_nullish_or_empty_input(self) -> None:
    assert normalize_ocr_reference(None) == ""
    assert normalize_ocr_reference("") == ""


class TestCounterpartyNeedle:
  def test_takes_the_first_distinctive_token_hi3g_access_ab_to_hi3g(self) -> None:
    assert counterparty_needle("Hi3G Access AB") == "hi3g"

  def test_skips_a_leading_legal_form(self) -> None:
    assert counterparty_needle("AB Volvo") == "volvo"
    assert counterparty_needle("Aktiebolaget Elektro") == "elektro"
    assert counterparty_needle("Handelsbolaget Bröderna Ek") == "bröderna"

  def test_keeps_swedish_letters(self) -> None:
    assert counterparty_needle("Leverantör AB") == "leverantör"
    assert counterparty_needle("Åkeriet i Örebro AB") == "åkeriet"

  def test_keeps_two_letter_initialisms_a_bank_writes_verbatim(self) -> None:
    assert counterparty_needle("SJ AB") == "sj"
    assert counterparty_needle("3M Svenska AB") == "3m"
    assert counterparty_needle("DB Schenker") == "db"

  def test_strips_punctuation_inside_a_token(self) -> None:
    assert counterparty_needle("Acme, Inc.") == "acme"
    assert counterparty_needle("H&M Hennes & Mauritz AB") == "hm"

  def test_returns_none_when_nothing_usable_remains(self) -> None:
    for name in ("AB", "3 AB", "", None, "   "):
      assert counterparty_needle(name) is None

  def test_never_yields_postgrest_filter_dsl_or_like_metacharacters(self) -> None:
    for name in ("Acme,fake.eq.true", "50% Off_AB", "a\\b(c)", "x.ilike.%", "Kalle & Co"):
      needle = counterparty_needle(name)
      assert needle is not None
      assert COUNTERPARTY_NEEDLE_SHAPE.fullmatch(needle)
      assert not re.search(r"[,.()%_\\]", needle)
    assert counterparty_needle("Acme,fake.eq.true") == "acmefakeeqtrue"

  def test_caps_the_needle_so_an_oversized_token_still_yields_a_bounded_prefix_probe(self) -> None:
    assert counterparty_needle("x" * 300) == "x" * 40


class TestCounterpartySearchTerms:
  def test_normalises_every_token_of_three_or_more_characters_and_drops_legal_forms(self) -> None:
    assert counterparty_search_terms("Hi3G Access AB") == ["hi3g", "access"]
    assert counterparty_search_terms("Acme, Inc.") == ["acme"]
    assert counterparty_search_terms("SJ AB") == []
    assert counterparty_search_terms(None) == []


class TestCounterpartySweepLogic:
  def test_nests_the_kronor_clause_and_both_name_columns_under_one_and(self) -> None:
    assert (
      counterparty_sweep_logic("currency.is.null,currency.eq.SEK", "hi3g")
      == "and(or(currency.is.null,currency.eq.SEK),or(merchant_name.ilike.*hi3g*,description.ilike.*hi3g*))"
    )

  def test_wraps_a_single_currency_clause_in_its_own_or(self) -> None:
    assert counterparty_sweep_logic("currency.eq.EUR", "volvo") == "and(or(currency.eq.EUR),or(merchant_name.ilike.*volvo*,description.ilike.*volvo*))"

  def test_refuses_a_needle_that_could_carry_dsl_or_like_metacharacters(self) -> None:
    for needle in ("a,b", "x.ilike.%", ""):
      with pytest.raises(ValueError, match="letters and digits"):
        counterparty_sweep_logic("currency.eq.SEK", needle)


# ── duplicate-guard-currency.ts ──


class TestNormalizeCurrencyCode:
  def test_treats_null_and_empty_as_sek(self) -> None:
    assert normalize_currency_code(None) == "SEK"
    assert normalize_currency_code("") == "SEK"

  def test_upper_cases(self) -> None:
    assert normalize_currency_code("eur") == "EUR"


class TestCurrencyRowFilter:
  def test_accepts_null_as_kronor_for_sek(self) -> None:
    assert currency_row_filter("SEK") == "currency.is.null,currency.eq.SEK"

  def test_is_an_exact_match_for_a_foreign_code(self) -> None:
    assert currency_row_filter("EUR") == "currency.eq.EUR"


class TestToleranceBand:
  def test_is_symmetric_around_the_magnitude_and_sign_agnostic(self) -> None:
    assert tolerance_band(10000, PCT) == {"low": 9800, "high": 10200}
    assert tolerance_band(-10000, PCT) == {"low": 9800, "high": 10200}


class TestPlanAmountSweeps:
  def test_sek_reference_exactly_one_sweep(self) -> None:
    plan = plan_amount_sweeps({"amount": 12500, "currency": "SEK", "sek": 12500}, PCT)
    assert plan["sweeps"] == [{"currencyFilter": "currency.is.null,currency.eq.SEK", "currency": "SEK", "low": 12250, "high": 12750}]
    assert plan["crossCurrencyUnverifiable"] is False

  def test_foreign_reference_with_a_sek_value_own_currency_sweep_plus_a_sek_sweep(self) -> None:
    plan = plan_amount_sweeps({"amount": 1000, "currency": "EUR", "sek": 11500}, PCT)
    assert plan["sweeps"] == [
      {"currencyFilter": "currency.eq.EUR", "currency": "EUR", "low": 980, "high": 1020},
      {"currencyFilter": "currency.is.null,currency.eq.SEK", "currency": "SEK", "low": 11270, "high": 11730},
    ]
    assert plan["crossCurrencyUnverifiable"] is False

  def test_foreign_reference_without_a_sek_value_only_the_same_currency_sweep_flagged(self) -> None:
    plan = plan_amount_sweeps({"amount": 1000, "currency": "EUR", "sek": None}, PCT)
    assert [s["currency"] for s in plan["sweeps"]] == ["EUR"]
    assert plan["crossCurrencyUnverifiable"] is True

  def test_refuses_to_build_a_filter_from_a_non_iso_code(self) -> None:
    plan = plan_amount_sweeps({"amount": 1000, "currency": "SEK,FAKE.EQ.TRUE", "sek": None}, PCT)
    assert plan["sweeps"] == []
    assert plan["crossCurrencyUnverifiable"] is True


class TestMagnitudesWithinTolerance:
  def test_same_currency_compares_raw_magnitudes_sign_agnostic(self) -> None:
    ref = {"amount": 10000, "currency": "SEK", "sek": 10000}
    assert magnitudes_within_tolerance(ref, {"amount": -10000, "currency": "SEK", "sek": 10000}, PCT) is True
    assert magnitudes_within_tolerance(ref, {"amount": -10500, "currency": "SEK", "sek": 10500}, PCT) is False

  def test_cross_currency_a_1000_eur_reference_does_not_match_a_1000_sek_row(self) -> None:
    assert magnitudes_within_tolerance({"amount": 1000, "currency": "EUR", "sek": 11500}, {"amount": -1000, "currency": "SEK", "sek": 1000}, PCT) is False

  def test_cross_currency_a_1000_eur_reference_matches_the_11500_sek_row_that_paid_it(self) -> None:
    assert magnitudes_within_tolerance({"amount": 1000, "currency": "EUR", "sek": 11500}, {"amount": -11500, "currency": "SEK", "sek": 11500}, PCT) is True

  def test_cross_currency_with_no_sek_value_on_either_side_excluded(self) -> None:
    assert magnitudes_within_tolerance({"amount": 1000, "currency": "EUR", "sek": None}, {"amount": -1000, "currency": "SEK", "sek": 1000}, PCT) is False
    assert magnitudes_within_tolerance({"amount": 1000, "currency": "EUR", "sek": 11500}, {"amount": -11500, "currency": "USD", "sek": None}, PCT) is False


class TestInvoiceAmountSek:
  def test_sek_invoice_the_amount_itself_as_a_magnitude(self) -> None:
    assert invoice_amount_sek(-12500, "SEK") == 12500

  def test_foreign_invoice_pro_rates_total_sek_down_to_the_remaining_amount(self) -> None:
    assert invoice_amount_sek(400, "EUR", 1000, 11500) == 4600

  def test_foreign_invoice_falls_back_to_the_stored_exchange_rate(self) -> None:
    assert invoice_amount_sek(1000, "EUR", 1000, None, 11.5) == 11500

  def test_treats_total_sek_0_as_not_stored(self) -> None:
    assert invoice_amount_sek(1000, "EUR", 1000, 0, 11.5) == 11500
    assert invoice_amount_sek(1000, "EUR", 1000, 0, None) is None

  def test_returns_none_rather_than_the_raw_foreign_number_when_nothing_converts_it(self) -> None:
    assert invoice_amount_sek(1000, "EUR") is None
    assert invoice_amount_sek(1000, "EUR", 1000, None, 0) is None


# ── apply-invoice-payment.ts ──


def plan(invoice: dict, amount: float, opts: dict | None = None) -> dict:
  return plan_invoice_payment(invoice, amount, opts)


class TestPlanInvoicePayment:
  def test_marks_fully_paid_on_an_exact_payment(self) -> None:
    r = plan({"total": 1000, "paid_amount": 0, "remaining_amount": 1000}, 1000)
    assert r["ok"] is True
    assert r["plan"] == {"newPaidAmount": 1000, "newRemaining": 0, "isFullyPaid": True, "newStatus": "paid", "oreSettled": False}

  def test_marks_partially_paid_on_a_partial_payment(self) -> None:
    p = plan({"total": 1000, "paid_amount": 0, "remaining_amount": 1000}, 400)["plan"]
    assert (p["newStatus"], p["newPaidAmount"], p["newRemaining"], p["isFullyPaid"]) == ("partially_paid", 400, 600, False)

  def test_accumulates_onto_an_existing_paid_amount(self) -> None:
    p = plan({"total": 1000, "paid_amount": 600, "remaining_amount": 400}, 400)["plan"]
    assert (p["newPaidAmount"], p["isFullyPaid"]) == (1000, True)

  def test_rejects_overpayment(self) -> None:
    r = plan({"total": 1000, "paid_amount": 0, "remaining_amount": 1000}, 1500)
    assert r["ok"] is False
    assert r["code"] == "MATCH_AMOUNT_EXCEEDS_REMAINING"
    assert r["details"] == {"transaction_amount": 1500, "remaining_amount": 1000, "excess": 500}

  def test_accepts_a_sub_ore_overshoot_but_rejects_a_real_one_ore_over(self) -> None:
    assert plan({"total": 1000, "remaining_amount": 1000}, 1000.004)["ok"] is True
    assert plan({"total": 1000, "remaining_amount": 1000}, 1000.01)["ok"] is False

  def test_falls_back_to_total_minus_paid_amount_when_remaining_amount_is_absent(self) -> None:
    assert plan({"total": 1000, "paid_amount": 300}, 700)["ok"] is True
    assert plan({"total": 1000, "paid_amount": 300}, 701)["ok"] is False

  def test_overshoot_tolerance_is_half_an_ore(self) -> None:
    assert Decimal("0.005") == PAYMENT_OVERSHOOT_TOLERANCE


class TestAbsorbOreRounding:
  def test_settles_in_full_when_the_customer_paid_the_rounded_up_att_betala(self) -> None:
    r = plan({"total": 1234.75, "paid_amount": 0, "remaining_amount": 1234.75}, 1235, {"absorbOreRounding": True})
    assert r["plan"] == {"newPaidAmount": 1234.75, "newRemaining": 0, "isFullyPaid": True, "newStatus": "paid", "oreSettled": True}

  def test_settles_a_sub_krona_short_payment_in_full(self) -> None:
    p = plan({"total": 1000.4, "paid_amount": 0, "remaining_amount": 1000.4}, 1000, {"absorbOreRounding": True})["plan"]
    assert (p["newStatus"], p["newPaidAmount"], p["newRemaining"], p["oreSettled"]) == ("paid", Decimal("1000.4"), 0, True)

  def test_still_rejects_an_overshoot_beyond_the_ore_band(self) -> None:
    assert plan({"total": 1000, "paid_amount": 0, "remaining_amount": 1000}, 1001.25, {"absorbOreRounding": True})["ok"] is False

  def test_rejects_an_overshoot_of_exactly_1_kr(self) -> None:
    assert plan({"total": 1000, "paid_amount": 0, "remaining_amount": 1000}, 1001, {"absorbOreRounding": True})["ok"] is False

  def test_a_1_kr_or_more_short_payment_stays_a_real_partial(self) -> None:
    p = plan({"total": 1000, "paid_amount": 0, "remaining_amount": 1000}, 999, {"absorbOreRounding": True})["plan"]
    assert (p["newStatus"], p["newRemaining"], p["oreSettled"]) == ("partially_paid", 1, False)

  def test_without_the_opt_in_the_sub_krona_overshoot_is_still_rejected(self) -> None:
    assert plan({"total": 1234.75, "paid_amount": 0, "remaining_amount": 1234.75}, 1235)["ok"] is False


INV = {"total": 1234.75, "paid_amount": 0, "remaining_amount": 1234.75}


def lines(*specs: tuple[str, float, float]) -> list[dict]:
  return [{"account_number": a, "debit_amount": d, "credit_amount": c} for a, d, c in specs]


class TestPlanInvoicePaymentForLines:
  def test_absorbs_when_the_lines_carry_the_exact_residual_on_3740(self) -> None:
    r = plan_invoice_payment_for_lines(INV, 1235, lines(("1930", 1235, 0), ("1510", 0, 1234.75), ("3740", 0, 0.25)), "SEK")
    p = r["plan"]
    assert (p["newStatus"], p["newPaidAmount"], p["oreSettled"]) == ("paid", 1234.75, True)

  def test_short_payment_lines_with_a_3740_debit_residual_settle_in_full(self) -> None:
    r = plan_invoice_payment_for_lines(
      {"total": 1000.4, "paid_amount": 0, "remaining_amount": 1000.4}, 1000, lines(("1930", 1000, 0), ("1510", 0, 1000.4), ("3740", 0.4, 0)), "SEK"
    )
    assert r["plan"]["newStatus"] == "paid"

  def test_a_sub_krona_short_without_a_3740_line_stays_a_real_partial(self) -> None:
    p = plan_invoice_payment_for_lines(INV, 1234, lines(("1930", 1234, 0), ("1510", 0, 1234)), "SEK")["plan"]
    assert (p["newStatus"], p["newRemaining"], p["oreSettled"]) == ("partially_paid", 0.75, False)

  def test_a_sub_krona_overshoot_without_a_3740_line_is_rejected(self) -> None:
    assert plan_invoice_payment_for_lines(INV, 1235.25, lines(("1930", 1235.25, 0), ("1510", 0, 1235.25)), "SEK")["ok"] is False

  def test_a_3740_amount_that_does_not_match_the_residual_falls_back_to_the_strict_plan(self) -> None:
    assert plan_invoice_payment_for_lines(INV, 1235.25, lines(("1930", 1235.25, 0), ("1510", 0, 1235), ("3740", 0, 0.25)), "SEK")["ok"] is False

  def test_never_absorbs_for_non_sek_invoices(self) -> None:
    r = plan_invoice_payment_for_lines(
      {"total": 100, "paid_amount": 0, "remaining_amount": 100}, 100.25, lines(("1930", 100.25, 0), ("1510", 0, 100), ("3740", 0, 0.25)), "EUR"
    )
    assert r["ok"] is False

  def test_without_lines_it_behaves_exactly_like_the_strict_plan(self) -> None:
    assert plan_invoice_payment_for_lines(INV, 1234.75, None, "SEK")["ok"] is True
    assert plan_invoice_payment_for_lines(INV, 1235, None, "SEK")["ok"] is False


# 999,75 issued as Dr 1510 1 000 / Cr 3740 0,25: 1510 carries 1 000.
UP = {"total": 999.75, "paid_amount": 0, "remaining_amount": 999.75}
# 1 000,40 issued as Dr 1510 1 000 / Dr 3740 0,40: 1510 carries 1 000.
DOWN = {"total": 1000.4, "paid_amount": 0, "remaining_amount": 1000.4}


class TestTheIssueVerifikatBookedTheOresavrundning:
  """A settlement in full clears what 1510 carries."""

  def refused(self, code: str, invoice: dict[str, object], paid: float, *rows: tuple[str, float, float], carried: float = 1000) -> dict[str, object]:
    r = plan_invoice_payment_for_lines(invoice, paid, lines(*rows), "SEK", carried)
    assert (r["ok"], r.get("code")) == (False, code)
    return r["details"]

  def settles(self, invoice: dict[str, object], paid: float, *rows: tuple[str, float, float], carried: float | None = 1000) -> None:
    r = plan_invoice_payment_for_lines(invoice, paid, lines(*rows), "SEK", carried)
    assert r["ok"], r
    assert (r["plan"]["newStatus"], r["plan"]["newPaidAmount"], r["plan"]["newRemaining"]) == ("paid", invoice["total"], 0)

  def test_lines_clearing_what_1510_carries_with_no_3740_settle_in_full_crm_1553(self) -> None:
    self.settles(INV, 1235, ("1930", 1235, 0), ("1510", 0, 1235), carried=1235)
    # Without the ledger figure the same lines are a sub-krona overshoot, refused.
    assert plan_invoice_payment_for_lines(INV, 1235, lines(("1930", 1235, 0), ("1510", 0, 1235)), "SEK")["ok"] is False

  def test_refuses_lines_that_clear_only_the_reskontra_figure(self) -> None:
    details = self.refused("INVOICE_PAID_ORE_LEFT", UP, 999.75, ("1930", 999.75, 0), ("1510", 0, 999.75))
    assert details == {"carried": 1000, "cleared": 999.75, "left": 0.25}

  def test_refuses_any_other_figure_inside_the_ore_band_of_what_1510_carries(self) -> None:
    self.refused("INVOICE_PAID_ORE_LEFT", UP, 999.75, ("1930", 999.75, 0), ("1510", 0, 999.7), ("3740", 0, 0.05))

  def test_rounded_down_refuses_lines_that_credit_1510_the_ore_total(self) -> None:
    details = self.refused("INVOICE_PAID_ORE_LEFT", DOWN, 1000.4, ("1930", 1000.4, 0), ("1510", 0, 1000.4))
    assert details == {"carried": 1000, "cleared": Decimal("1000.4"), "left": Decimal("-0.4")}
    self.refused("INVOICE_PAID_ORE_LEFT", DOWN, 1000.4, ("1930", 1000, 0), ("3740", 0.4, 0), ("1510", 0, 1000.4))

  def test_lines_that_clear_what_1510_carries_settle_in_full_whatever_reached_the_bank(self) -> None:
    self.settles(UP, 1000, ("1930", 1000, 0), ("1510", 0, 1000))
    # The customer paid the exact total, not "Att betala": 3740 takes the öre back. The doors pay what the rows debit,
    # 3740 included (1 000).
    for paid in (1000, 999.75):
      self.settles(UP, paid, ("1930", 999.75, 0), ("3740", 0.25, 0), ("1510", 0, 1000))
    down = plan_invoice_payment_for_lines(DOWN, 1000.4, lines(("1930", 1000.4, 0), ("1510", 0, 1000), ("3740", 0, 0.4)), "SEK", 1000)
    assert down["plan"]["newStatus"] == "paid"
    assert plan_invoice_payment_for_lines(DOWN, 1000, lines(("1930", 1000, 0), ("1510", 0, 1000)), "SEK", 1000)["plan"]["newStatus"] == "paid"

  def test_a_part_payment_is_planned_as_before_the_last_payment_clears_the_rest_of_what_1510_carries(self) -> None:
    p = plan_invoice_payment_for_lines(UP, 500, lines(("1930", 500, 0), ("1510", 0, 500)), "SEK", 1000)["plan"]
    assert (p["newStatus"], p["newRemaining"]) == ("partially_paid", 499.75)
    rest = {"total": 999.75, "paid_amount": 500, "remaining_amount": 499.75}
    self.settles(rest, 500, ("1930", 499.75, 0), ("1510", 0, 500), ("3740", 0.25, 0), carried=500)
    details = self.refused("INVOICE_PAID_ORE_LEFT", rest, 499.75, ("1930", 499.75, 0), ("1510", 0, 499.75), carried=500)
    assert details == {"carried": 500, "cleared": 499.75, "left": 0.25}

  def test_lines_that_pay_a_krona_or_more_off_the_remainder_are_planned_as_before(self) -> None:
    self.refused("MATCH_AMOUNT_EXCEEDS_REMAINING", UP, 1500, ("1930", 1500, 0), ("1510", 0, 1000), ("2420", 0, 500))

  def test_a_krona_or_more_on_3740_is_not_oresavrundning(self) -> None:
    self.refused("MATCH_AMOUNT_EXCEEDS_REMAINING", UP, 1000, ("1930", 1, 0), ("3740", 999, 0), ("1510", 0, 1000))

  def test_1513_skatteverkets_share_is_not_what_the_customer_clears(self) -> None:
    self.refused("INVOICE_PAID_ORE_LEFT", UP, 999.75, ("1930", 999.75, 0), ("1513", 0, 0.25), ("1510", 0, 999.75))

  def test_an_invoice_whose_1510_carries_its_remainder_is_planned_exactly_as_before(self) -> None:
    for carried in (None, 999.75):
      self.settles(UP, 999.75, ("1930", 999.75, 0), ("1510", 0, 999.75), carried=carried)

  def test_a_gap_of_a_krona_or_more_is_not_rounding_and_is_planned_as_before(self) -> None:
    self.settles(UP, 999.75, ("1930", 999.75, 0), ("1510", 0, 998.75), ("3010", 0, 1))


class TestPaidLinesOreLeft:
  def test_rows_at_the_reskontra_figure_leave_the_ore_the_issue_verifikat_put_on_1510(self) -> None:
    up = paid_lines_ore_left(UP, lines(("1930", 1000, 0), ("1510", 0, 999.75), ("3740", 0, 0.25)), "SEK", 1000)
    assert up == {"carried": 1000, "cleared": 999.75, "left": 0.25}
    down = paid_lines_ore_left(DOWN, lines(("1930", 1000, 0), ("3740", 0.4, 0), ("1510", 0, 1000.4)), "SEK", 1000)
    assert down == {"carried": 1000, "cleared": Decimal("1000.4"), "left": Decimal("-0.4")}

  def test_rows_that_clear_what_1510_carries_leave_nothing(self) -> None:
    assert paid_lines_ore_left(UP, lines(("1930", 1000, 0), ("1510", 0, 1000)), "SEK", 1000) is None
    assert paid_lines_ore_left(UP, lines(("1930", 999.75, 0), ("3740", 0.25, 0), ("1510", 0, 1000)), "SEK", 1000) is None

  def test_sums_what_each_row_stores_to_the_ore_not_the_raw_amounts(self) -> None:
    # 333,334 x 3 reads 1 000 raw; journal_entry_lines stores 333,33 x 3.
    rows = lines(("1930", 1000, 0), ("1510", 0, 333.334), ("1510", 0, 333.334), ("1510", 0, 333.332), ("3740", 0, 0.01))
    assert paid_lines_ore_left(UP, rows, "SEK", 1000) == {"carried": 1000, "cleared": Decimal("999.99"), "left": Decimal("0.01")}

  def test_1513_is_never_what_the_rows_clear_for_the_customer(self) -> None:
    assert paid_lines_ore_left(UP, lines(("1930", 1000.25, 0), ("1510", 0, 1000), ("1513", 0, 0.25)), "SEK", 1000) is None

  def test_answers_nothing_when_1510_carries_the_remainder_the_ledger_cannot_say_or_the_invoice_is_foreign(self) -> None:
    rows = lines(("1930", 1000, 0), ("1510", 0, 999.75), ("3740", 0, 0.25))
    assert paid_lines_ore_left(UP, rows, "SEK", 999.75) is None
    assert paid_lines_ore_left(UP, rows, "SEK", None) is None
    assert paid_lines_ore_left(UP, rows, "EUR", 1000) is None


ROT_CASH_LINES = lines(("1930", 86800, 0), ("1513", 37200, 0), ("3001", 0, 99200), ("2611", 0, 24800))


class TestDeriveCustomerSettlementAmount:
  def test_excludes_the_1513_leg_on_a_rot_invoice(self) -> None:
    assert derive_customer_settlement_amount(ROT_CASH_LINES, 37200) == 86800

  def test_is_the_plain_debit_sum_without_any_1513_line(self) -> None:
    plain = lines(("1930", 1000, 0), ("1510", 0, 1000))
    assert derive_customer_settlement_amount(plain, 0) == 1000
    assert derive_customer_settlement_amount(plain, 37200) == 1000

  def test_with_cap_0_a_hand_added_1513_debit_still_counts_as_payment(self) -> None:
    assert derive_customer_settlement_amount(lines(("1930", 900, 0), ("1513", 100, 0), ("1510", 0, 1000)), 0) == 1000

  def test_excludes_at_most_the_deduction_cap_when_the_1513_debit_overshoots_it(self) -> None:
    assert derive_customer_settlement_amount(lines(("1930", 86800, 0), ("1513", 40000, 0), ("3001", 0, 102000), ("2611", 0, 24800)), 37200) == 89600

  def test_nets_1513_debits_against_1513_credits_before_excluding(self) -> None:
    assert derive_customer_settlement_amount([*ROT_CASH_LINES, *lines(("1513", 500, 0), ("1513", 0, 500))], 37200) == 87300

  def test_a_net_1513_credit_is_not_added_to_the_settlement(self) -> None:
    assert derive_customer_settlement_amount(lines(("1930", 1000, 0), ("1513", 0, 200), ("1510", 0, 800)), 37200) == 1000

  def test_leaves_3740_ore_legs_untouched_and_rounds_float_sums(self) -> None:
    mixed = lines(("1930", 86800.4, 0), ("1513", 37200, 0), ("3740", 0.1, 0), ("3001", 0, 99200.5), ("2611", 0, 24800))
    assert derive_customer_settlement_amount(mixed, 37200) == Decimal("86800.5")
