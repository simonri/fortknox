"""Ports of the pure invoicing.api.04 lib tests: contrast-check.test.ts (15 cases), customer-share.test.ts (14 cases)
and credit-note-send-mode.test.ts (2 cases). Amounts the TS compared as numbers are compared as the Decimal of that
double."""

import math
from decimal import Decimal

import pytest
from api.invoices.contrast_check import get_contrast_ratio
from api.invoices.customer_share import invoice_customer_outstanding, invoice_customer_share
from api.invoices.seller_vat_number import get_credit_note_send_mode
from api.money import from_double, round_ore_double

# ── contrast-check.test.ts ──────────────────────────────────────────────────────────────────────────────────────────


class TestGetContrastRatio:
  def test_returns_21_for_black_on_white(self) -> None:
    assert get_contrast_ratio("#000000", "#ffffff") == pytest.approx(21, abs=0.05)

  def test_returns_21_regardless_of_argument_order(self) -> None:
    assert get_contrast_ratio("#ffffff", "#000000") == pytest.approx(21, abs=0.05)

  def test_returns_1_for_white_on_white(self) -> None:
    assert get_contrast_ratio("#ffffff", "#ffffff") == pytest.approx(1, abs=5e-6)

  def test_returns_1_for_black_on_black(self) -> None:
    assert get_contrast_ratio("#000000", "#000000") == pytest.approx(1, abs=5e-6)

  def test_pdf_default_heading_color_passes_with_ratio_above_15(self) -> None:
    assert get_contrast_ratio("#1a1a1a", "#ffffff") > 15

  def test_yellow_on_white_has_very_low_contrast(self) -> None:
    ratio = get_contrast_ratio("#ffff00", "#ffffff")
    assert 1.0 < ratio < 1.2

  def test_accepts_uppercase_hex(self) -> None:
    assert get_contrast_ratio("#1A1A1A", "#FFFFFF") == pytest.approx(get_contrast_ratio("#1a1a1a", "#ffffff"), abs=5e-6)

  def test_throws_on_invalid_hex_format(self) -> None:
    for bad in ("1a1a1a", "#fff", "#zzzzzz"):
      with pytest.raises(ValueError, match=f"Invalid hex color: {bad}"):
        get_contrast_ratio(bad, "#ffffff")


def passes_aa(fg: str, bg: str) -> bool:
  """WCAG 2.2 AA for normal text, the threshold lib/branding/resolve.ts applies."""
  return get_contrast_ratio(fg, bg) >= 4.5


class TestWcagAAOnWhite:
  def test_passes_for_the_pdf_default_primary_color(self) -> None:
    assert passes_aa("#1a1a1a", "#ffffff") is True

  def test_passes_for_the_pdf_default_accent_color(self) -> None:
    assert passes_aa("#666666", "#ffffff") is True

  def test_fails_for_pure_yellow_on_white(self) -> None:
    assert passes_aa("#ffff00", "#ffffff") is False

  def test_terracotta_passes_aa_on_white(self) -> None:
    assert passes_aa("#c2410c", "#ffffff") is True

  def test_sage_fails_aa_on_white(self) -> None:
    assert passes_aa("#84a98c", "#ffffff") is False

  def test_ochre_fails_aa_on_white(self) -> None:
    assert passes_aa("#d4a373", "#ffffff") is False

  def test_a_very_dark_sage_passes_aa_on_white(self) -> None:
    assert passes_aa("#2d5a3e", "#ffffff") is True


# ── customer-share.test.ts ──────────────────────────────────────────────────────────────────────────────────────────

# Arbetskostnad 20 000 + moms 5 000 = 25 000, ROT 30 % of labor incl. moms = 7 500, customer share 17 500.
ROT = {"id": "rot", "subtotal": 20000, "vat_amount": 5000, "total": 25000, "deduction_total": 7500}
PLAIN = {"id": "plain", "subtotal": 10000, "vat_amount": 2500, "total": 12500, "deduction_total": None}


def d(value: float) -> Decimal:
  return from_double(value)


class TestInvoiceCustomerShare:
  def test_is_the_total_on_a_plain_invoice_returned_exactly_as_stored(self) -> None:
    assert invoice_customer_share(PLAIN) == d(12500)
    assert invoice_customer_share({"total": 1234.56}) == Decimal("1234.56")

  def test_treats_a_null_undefined_or_zero_deduction_as_no_deduction(self) -> None:
    assert invoice_customer_share({"total": 25000, "deduction_total": None}) == d(25000)
    assert invoice_customer_share({"total": 25000}) == d(25000)
    assert invoice_customer_share({"total": 25000, "deduction_total": 0}) == d(25000)
    assert invoice_customer_share({"total": 25000, "deduction_total": math.nan}) == d(25000)

  def test_subtracts_the_rot_rut_deduction(self) -> None:
    assert invoice_customer_share(ROT) == d(17500)

  def test_follows_the_sign_of_the_total_on_a_credit_note(self) -> None:
    credit = {**ROT, "id": "credit", "total": -25000, "vat_amount": -5000, "subtotal": -20000, "credited_invoice_id": ROT["id"]}
    assert credit["deduction_total"] == 7500
    assert invoice_customer_share(credit) == d(-17500)
    assert invoice_customer_share(ROT) + invoice_customer_share(credit) == 0

  def test_rounds_to_the_ore_without_float_drift(self) -> None:
    assert invoice_customer_share({"total": 1000.1, "deduction_total": 300.2}) == Decimal("699.9")
    assert invoice_customer_share({"total": 1234.56, "deduction_total": 370.37}) == Decimal("864.19")


class TestInvoiceCustomerOutstanding:
  def test_is_zero_once_the_customer_has_paid_their_share(self) -> None:
    assert invoice_customer_outstanding(ROT, 17500) == 0

  def test_is_the_customer_residual_on_a_part_paid_rot_rut_invoice(self) -> None:
    assert invoice_customer_outstanding(ROT, 10000) == d(7500)

  def test_is_total_minus_paid_on_a_plain_invoice_signed(self) -> None:
    assert invoice_customer_outstanding(PLAIN, 0) == d(12500)
    assert invoice_customer_outstanding(PLAIN, 5000) == d(7500)
    assert invoice_customer_outstanding(PLAIN, 12500.4) == Decimal("-0.4")

  def test_keeps_the_sign_on_a_credit_note_so_a_refund_settles_it(self) -> None:
    credit = {**ROT, "id": "credit", "total": -25000, "credited_invoice_id": ROT["id"]}
    assert invoice_customer_outstanding(credit, 0) == d(-17500)
    assert invoice_customer_outstanding(credit, -17500) == 0

  def test_stays_in_lockstep_with_the_sql_guard_once_floored(self) -> None:
    def guard(total: float, paid: float, deduction: float) -> Decimal:
      return d(max(0.0, round_ore_double(total - paid - deduction)))

    rows: list[tuple[float, float, float | None]] = [
      (25000, 0, 7500),
      (25000, 17500, 7500),
      (25000, 10000, 7500),
      (25000, 17500.4, 7500),
      (12500, 0, None),
      (12500, 12500, 0),
      (1234.56, 370.37, 100.1),
    ]
    for total, paid, deduction in rows:
      outstanding = invoice_customer_outstanding({"total": total, "deduction_total": deduction}, paid)
      assert max(Decimal(0), outstanding) == guard(total, paid, deduction or 0)


class TestInvoiceCustomerShareWithAReclaimedDeduction:
  def test_adds_the_refused_share_back_onto_the_customer(self) -> None:
    assert invoice_customer_share({**ROT, "deduction_reclaimed_total": 2500}) == d(20000)
    assert invoice_customer_share({**ROT, "deduction_reclaimed_total": 7500}) == d(25000)

  def test_treats_null_undefined_and_zero_reclaimed_as_nothing_reclaimed(self) -> None:
    assert invoice_customer_share({**ROT, "deduction_reclaimed_total": None}) == d(17500)
    assert invoice_customer_share(ROT) == d(17500)
    assert invoice_customer_share({**ROT, "deduction_reclaimed_total": 0}) == d(17500)

  def test_never_reclaims_more_than_the_deduction(self) -> None:
    assert invoice_customer_share({**ROT, "deduction_reclaimed_total": 9000}) == d(25000)

  def test_feeds_the_outstanding(self) -> None:
    assert invoice_customer_outstanding({**ROT, "deduction_reclaimed_total": 2500}, 17500) == d(2500)


# ── credit-note-send-mode.test.ts ───────────────────────────────────────────────────────────────────────────────────


class TestGetCreditNoteSendMode:
  def test_prefers_email_when_delivery_is_available_and_the_customer_has_an_address(self) -> None:
    assert get_credit_note_send_mode(customer_has_email=True, is_sandbox=False, can_email=True) == "email"

  @pytest.mark.parametrize(
    ("customer_has_email", "is_sandbox", "can_email"),
    [(False, False, True), (True, True, True), (True, False, False)],
  )
  def test_falls_back_to_manual_issuance(self, customer_has_email: bool, is_sandbox: bool, can_email: bool) -> None:
    assert get_credit_note_send_mode(customer_has_email=customer_has_email, is_sandbox=is_sandbox, can_email=can_email) == "manual"
