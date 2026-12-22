"""Port of src/lib/invoices/__tests__/apply-supplier-payment.test.ts (40 cases): planSupplierPayment,
splitSupplierBankFee and planSupplierBankMatch. Amounts come back as Decimals; a TS `undefined` is None."""

from decimal import Decimal as D
from typing import Any

from api.invoices.apply_supplier_payment import plan_supplier_bank_match, plan_supplier_payment, split_supplier_bank_fee

# ── planSupplierPayment ──────────────────────────────────────────────────────────────────────────────────────────

INVOICE = {"total": 11231.25, "paid_amount": 0, "remaining_amount": 11231.25}
ABSORB = {"absorbOreRounding": True}


class TestPlanSupplierPayment:
  def test_settles_in_full_and_flags_ore_when_a_whole_krona_payment_is_a_sub_krona_short(self) -> None:
    r = plan_supplier_payment(INVOICE, 11231, ABSORB)
    assert r["ok"] is True
    assert r["plan"]["newStatus"] == "paid"
    assert r["plan"]["newRemaining"] == 0
    # The AP, not the cash, is fully cleared.
    assert r["plan"]["newPaidAmount"] == D("11231.25")
    assert r["plan"]["oreSettled"] is True

  def test_accepts_a_sub_krona_overpayment_as_oresavrundning_instead_of_rejecting_it(self) -> None:
    r = plan_supplier_payment({"total": 11231, "paid_amount": 0, "remaining_amount": 11231}, 11231.25, ABSORB)
    assert r["ok"] is True
    assert r["plan"]["newStatus"] == "paid"
    assert r["plan"]["oreSettled"] is True

  def test_leaves_a_krona_or_more_shortfall_as_a_genuine_partial(self) -> None:
    r = plan_supplier_payment(INVOICE, 5000, ABSORB)
    assert r["ok"] is True
    assert r["plan"]["newStatus"] == "partially_paid"
    assert r["plan"]["newRemaining"] == D("6231.25")
    assert r["plan"]["oreSettled"] is False

  def test_rejects_an_overpayment_beyond_the_1_kr_ore_band(self) -> None:
    r = plan_supplier_payment(INVOICE, 12000, ABSORB)
    assert r["ok"] is False
    assert r["code"] == "MATCH_SI_AMOUNT_EXCEEDS_REMAINING"
    assert r["details"]["remaining_amount"] == D("11231.25")

  def test_rejects_an_overpayment_of_exactly_one_krona_the_band_is_open_at_1(self) -> None:
    inv = {"total": 1000, "paid_amount": 0, "remaining_amount": 1000}
    r = plan_supplier_payment(inv, 1001, ABSORB)
    assert r["ok"] is False
    assert r["code"] == "MATCH_SI_AMOUNT_EXCEEDS_REMAINING"
    assert r["details"]["excess"] == 1
    assert plan_supplier_payment(inv, 1000.99, ABSORB)["ok"] is True

  def test_exact_payment_settles_fully_without_flagging_ore(self) -> None:
    r = plan_supplier_payment({"total": 1000, "paid_amount": 0, "remaining_amount": 1000}, 1000, ABSORB)
    assert r["ok"] is True
    assert r["plan"]["newStatus"] == "paid"
    assert r["plan"]["oreSettled"] is False

  def test_without_absorption_strands_the_sub_krona_remainder_as_a_partial(self) -> None:
    r = plan_supplier_payment(INVOICE, 11231)
    assert r["ok"] is True
    assert r["plan"]["newStatus"] == "partially_paid"
    assert r["plan"]["newRemaining"] == D("0.25")
    assert r["plan"]["oreSettled"] is False

  def test_without_absorption_rejects_even_a_sub_krona_overpayment(self) -> None:
    r = plan_supplier_payment({"total": 11231, "paid_amount": 0, "remaining_amount": 11231}, 11231.25)
    assert r["ok"] is False


# ── splitSupplierBankFee ─────────────────────────────────────────────────────────────────────────────────────────


class TestSplitSupplierBankFee:
  def test_splits_a_eur_card_payment_into_the_invoice_and_a_fee_at_the_bank_row_rate(self) -> None:
    # 1 749,70 EUR drawn (19 382,30 kr) for a 1 739,43 EUR invoice.
    r = split_supplier_bank_fee({"paymentAmount": 1749.7, "remaining": 1739.43, "bankSek": 19382.3, "invoiceRate": 11.055})
    assert r == {"paymentAmount": D("1739.43"), "bankSek": D("19268.53"), "feeSek": D("113.77")}

  def test_converts_the_fee_at_the_invoice_rate_when_the_bank_sek_is_unknown(self) -> None:
    r = split_supplier_bank_fee({"paymentAmount": 110, "remaining": 100, "bankSek": None, "invoiceRate": 11})
    assert r == {"paymentAmount": 100, "bankSek": None, "feeSek": 110}

  def test_leaves_an_exact_or_short_payment_untouched(self) -> None:
    args: dict[str, Any] = {"remaining": 1000, "bankSek": 1000, "invoiceRate": 1}
    assert split_supplier_bank_fee({**args, "paymentAmount": 1000})["feeSek"] == 0
    assert split_supplier_bank_fee({**args, "paymentAmount": 400, "bankSek": 400}) == {"paymentAmount": 400, "bankSek": 400, "feeSek": 0}

  def test_leaves_a_sub_krona_sek_overshoot_to_oresavrundning(self) -> None:
    r = split_supplier_bank_fee({"paymentAmount": 11232, "remaining": 11231.25, "bankSek": 11232, "invoiceRate": 1, "absorbOreRounding": True})
    assert r["feeSek"] == 0
    assert r["paymentAmount"] == 11232

  def test_books_an_excess_of_exactly_one_krona_as_a_fee_not_as_ore(self) -> None:
    r = split_supplier_bank_fee({"paymentAmount": 1001, "remaining": 1000, "bankSek": 1001, "invoiceRate": 1, "absorbOreRounding": True})
    assert r == {"paymentAmount": 1000, "bankSek": 1000, "feeSek": 1}

  def test_leaves_an_excess_above_the_residual_cap_for_plan_supplier_payment_to_reject(self) -> None:
    r = split_supplier_bank_fee({"paymentAmount": 12000, "remaining": 5000, "bankSek": 12000, "invoiceRate": 1})
    assert r == {"paymentAmount": 12000, "bankSek": 12000, "feeSek": 0}
    assert plan_supplier_payment({"total": 5000, "remaining_amount": 5000}, r["paymentAmount"])["ok"] is False

  def test_leaves_the_excess_unconverted_when_no_sek_figure_exists_at_all(self) -> None:
    r = split_supplier_bank_fee({"paymentAmount": 110, "remaining": 100, "bankSek": None, "invoiceRate": None})
    assert r["feeSek"] == 0


# ── planSupplierBankMatch ────────────────────────────────────────────────────────────────────────────────────────


def booked(**over: Any) -> dict[str, Any]:
  """A SEK invoice posted to 2440 at receipt (faktureringsmetoden)."""
  return {
    "total": 1000,
    "paid_amount": 0,
    "remaining_amount": 1000,
    "currency": "SEK",
    "exchange_rate": None,
    "registration_journal_entry_id": "je-registration",
    **over,
  }


def unbooked(**over: Any) -> dict[str, Any]:
  """The same invoice never booked: kontantmetoden books it at payment."""
  return booked(**{"registration_journal_entry_id": None, **over})


def tx(amount: float, currency: str = "SEK", amount_sek: float | None = None) -> dict[str, Any]:
  return {"amount": amount, "currency": currency, "amount_sek": amount_sek}


def plan(invoice: dict[str, Any], transaction: dict[str, Any], accounting_method: str = "accrual") -> dict[str, Any]:
  return plan_supplier_bank_match({"invoice": invoice, "transaction": transaction, "accountingMethod": accounting_method})


def matches(actual: dict[str, Any], expected: dict[str, Any]) -> bool:
  """toMatchObject: every expected key present with an equal value, nested dicts compared the same way."""
  for key, value in expected.items():
    if key not in actual:
      return False
    if isinstance(value, dict):
      if not isinstance(actual[key], dict) or not matches(actual[key], value):
        return False
    elif actual[key] != value:
      return False
  return True


class TestPlanSupplierBankMatchFaktureringsmetodenPureSek:
  def test_an_exact_payment_clears_the_debt_with_no_fee_and_no_ore_line(self) -> None:
    r = plan(booked(), tx(-1000))
    assert matches(r, {"ok": True, "plan": {"newStatus": "paid", "newPaidAmount": 1000, "newRemaining": 0, "settledAmount": 1000, "bankFeeSek": 0}})
    assert r["plan"]["booking"] == {"kind": "clearing", "paymentAmount": 1000, "sekClearingDebt": 1000, "bankFeeSek": 0}

  def test_a_fee_on_top_settles_the_invoice_in_full_and_books_the_excess_on_6570_not_on_2440(self) -> None:
    r = plan(booked(), tx(-1010))
    assert r["ok"] is True
    assert r["plan"]["bankFeeSek"] == 10
    assert r["plan"]["booking"] == {"kind": "clearing", "paymentAmount": 1000, "sekClearingDebt": 1000, "bankFeeSek": 10}
    # The supplier ledger records the debt, never more than the invoice.
    assert r["plan"]["newPaidAmount"] == 1000
    assert r["plan"]["settledAmount"] == 1000
    assert r["plan"]["newStatus"] == "paid"

  def test_a_whole_krona_payment_a_sub_krona_short_settles_in_full_3740(self) -> None:
    r = plan(booked(total=1234.44, remaining_amount=1234.44), tx(-1234))
    assert matches(
      r,
      {"ok": True, "plan": {"newStatus": "paid", "newPaidAmount": D("1234.44"), "newRemaining": 0, "settledAmount": D("1234.44"), "oreSettled": True}},
    )
    assert r["plan"]["booking"] == {"kind": "clearing", "paymentAmount": 1234, "sekClearingDebt": D("1234.44"), "bankFeeSek": 0}

  def test_a_whole_krona_payment_a_sub_krona_over_settles_in_full_3740_not_as_a_fee(self) -> None:
    r = plan(booked(total=1234.44, remaining_amount=1234.44), tx(-1235))
    assert matches(r, {"ok": True, "plan": {"newStatus": "paid", "oreSettled": True, "bankFeeSek": 0}})
    assert matches(r["plan"]["booking"], {"paymentAmount": 1235, "sekClearingDebt": D("1234.44")})

  def test_an_excess_of_exactly_one_krona_is_a_fee_on_6570_not_a_gap(self) -> None:
    r = plan(booked(), tx(-1001))
    assert matches(r, {"ok": True, "plan": {"newStatus": "paid", "newPaidAmount": 1000, "newRemaining": 0, "settledAmount": 1000, "bankFeeSek": 1}})
    assert r["plan"]["booking"] == {"kind": "clearing", "paymentAmount": 1000, "sekClearingDebt": 1000, "bankFeeSek": 1}

  def test_an_excess_of_exactly_one_krona_on_a_part_paid_invoice_is_a_fee_paid_amount_stays_at_the_total(self) -> None:
    r = plan(booked(paid_amount=500, remaining_amount=500), tx(-501))
    assert matches(r, {"ok": True, "plan": {"newStatus": "paid", "newPaidAmount": 1000, "newRemaining": 0, "settledAmount": 500, "bankFeeSek": 1}})
    assert matches(r["plan"]["booking"], {"paymentAmount": 500, "sekClearingDebt": 500, "bankFeeSek": 1})

  def test_a_payment_a_krona_or_more_short_is_a_partial(self) -> None:
    r = plan(booked(), tx(-500))
    assert matches(r, {"ok": True, "plan": {"newStatus": "partially_paid", "newPaidAmount": 500, "newRemaining": 500, "settledAmount": 500}})
    assert matches(r["plan"]["booking"], {"paymentAmount": 500, "sekClearingDebt": 1000})

  def test_completing_a_part_paid_invoice_settles_only_what_remained(self) -> None:
    r = plan(booked(paid_amount=400, remaining_amount=600), tx(-600))
    assert matches(r, {"ok": True, "plan": {"newStatus": "paid", "newPaidAmount": 1000, "newRemaining": 0, "settledAmount": 600}})

  def test_refuses_an_overshoot_past_the_fee_cap_before_anything_is_booked(self) -> None:
    r = plan(booked(total=5000, remaining_amount=5000), tx(-50000))
    assert r == {
      "ok": False,
      "code": "MATCH_SI_AMOUNT_EXCEEDS_REMAINING",
      "details": {"transaction_amount": 50000, "remaining_amount": 5000, "excess": 45000},
    }


def eur(**over: Any) -> dict[str, Any]:
  return booked(**{"total": 100, "remaining_amount": 100, "currency": "EUR", "exchange_rate": 11, **over})


class TestPlanSupplierBankMatchFaktureringsmetodenForeignCurrency:
  def test_clears_2440_at_the_booked_sek_and_books_the_kursvinst_against_the_bank_sek(self) -> None:
    r = plan(eur(), tx(-100, "EUR", -1050))
    assert matches(r, {"ok": True, "plan": {"newStatus": "paid", "settledAmount": 100}})
    assert r["plan"]["booking"] == {"kind": "clearing", "paymentAmount": 1100, "exchangeRateDifference": 50, "bankFeeSek": 0, "apInInvoiceCurrency": 100}

  def test_a_sek_row_paying_a_foreign_invoice_settles_what_remains_with_the_kursforlust(self) -> None:
    r = plan(eur(), tx(-1150))
    assert matches(r, {"ok": True, "plan": {"newStatus": "paid", "newPaidAmount": 100, "settledAmount": 100}})
    assert matches(r["plan"]["booking"], {"paymentAmount": 1100, "exchangeRateDifference": -50})

  def test_a_foreign_row_without_amount_sek_books_at_the_invoice_rate_with_no_kursdifferens(self) -> None:
    r = plan(eur(), tx(-100, "EUR"))
    assert r["ok"] is True
    assert r["plan"]["booking"] == {"kind": "clearing", "paymentAmount": 1100, "bankFeeSek": 0, "apInInvoiceCurrency": 100}

  def test_splits_a_eur_card_fee_on_top_at_the_bank_row_rate(self) -> None:
    r = plan(eur(total=1739.43, remaining_amount=1739.43, exchange_rate=11.055), tx(-1749.7, "EUR", -19382.3))
    assert matches(r, {"ok": True, "plan": {"newStatus": "paid", "newPaidAmount": D("1739.43"), "bankFeeSek": D("113.77")}})
    # apInInvoiceCurrency is the invoice's EUR, not the row's: the fee is not 2440's.
    assert r["plan"]["booking"] == {
      "kind": "clearing",
      "paymentAmount": D("19229.4"),
      "exchangeRateDifference": D("-39.13"),
      "bankFeeSek": D("113.77"),
      "apInInvoiceCurrency": D("1739.43"),
    }

  def test_refuses_when_neither_the_bank_row_nor_the_invoice_yields_a_sek_figure(self) -> None:
    assert plan(eur(exchange_rate=None), tx(-100, "EUR")) == {
      "ok": False,
      "code": "SI_FX_RATE_MISSING",
      "details": {"transaction_currency": "EUR", "invoice_currency": "EUR"},
    }


class TestPlanSupplierBankMatchKontantmetoden:
  def test_books_a_never_booked_sek_invoice_at_payment_with_the_bank_sek(self) -> None:
    r = plan(unbooked(), tx(-1000), "cash")
    assert matches(r, {"ok": True, "plan": {"newStatus": "paid", "settledAmount": 1000}})
    assert r["plan"]["booking"] == {"kind": "cash", "settledBankSek": 1000, "bankFeeSek": 0}

  def test_passes_a_fee_on_top_to_the_cash_builder(self) -> None:
    r = plan(unbooked(), tx(-1010), "cash")
    assert matches(r, {"ok": True, "plan": {"newPaidAmount": 1000, "bankFeeSek": 10}})
    assert r["plan"]["booking"] == {"kind": "cash", "settledBankSek": 1000, "bankFeeSek": 10}

  def test_books_an_excess_of_exactly_one_krona_as_a_fee(self) -> None:
    r = plan(unbooked(), tx(-1001), "cash")
    assert matches(r, {"ok": True, "plan": {"newStatus": "paid", "newPaidAmount": 1000, "bankFeeSek": 1}})
    assert r["plan"]["booking"] == {"kind": "cash", "settledBankSek": 1000, "bankFeeSek": 1}

  def test_absorbs_ore_a_whole_krona_row_a_sub_krona_short_settles_in_full(self) -> None:
    r = plan(unbooked(total=1234.44, remaining_amount=1234.44), tx(-1234), "cash")
    assert matches(r, {"ok": True, "plan": {"newStatus": "paid", "oreSettled": True}})
    assert r["plan"]["booking"] == {"kind": "cash", "settledBankSek": 1234, "bankFeeSek": 0}

  def test_refuses_a_partial_payment_of_a_never_booked_invoice(self) -> None:
    assert plan(unbooked(), tx(-500), "cash") == {
      "ok": False,
      "code": "SI_CASH_PARTIAL_UNSUPPORTED",
      "details": {"reason": "partial_payment", "payment_amount": 500, "remaining_amount": 1000},
    }

  def test_refuses_completing_a_previously_part_paid_never_booked_invoice(self) -> None:
    r = plan(unbooked(paid_amount=400, remaining_amount=600), tx(-600), "cash")
    assert matches(r, {"ok": False, "code": "SI_CASH_PARTIAL_UNSUPPORTED", "details": {"reason": "previously_partially_paid"}})

  def test_refuses_a_partial_foreign_payment_across_rates(self) -> None:
    r = plan(unbooked(total=100, remaining_amount=100, currency="EUR", exchange_rate=11), tx(-50, "EUR", -560), "cash")
    assert r == {
      "ok": False,
      "code": "MATCH_SI_CASH_FX_UNSUPPORTED",
      "details": {"exchangeRateDifference": -10, "invoiceCurrency": "EUR", "transactionCurrency": "EUR"},
    }

  def test_pins_a_full_foreign_settlement_to_the_sek_that_left_the_bank(self) -> None:
    r = plan(unbooked(total=100, remaining_amount=100, currency="EUR", exchange_rate=11), tx(-1150), "cash")
    assert r["ok"] is True
    assert r["plan"]["booking"] == {"kind": "cash", "settledBankSek": 1150, "bankFeeSek": 0}

  def test_keeps_the_invoice_rate_on_a_same_rate_foreign_settlement(self) -> None:
    r = plan(unbooked(total=100, remaining_amount=100, currency="EUR", exchange_rate=11), tx(-100, "EUR"), "cash")
    assert r["ok"] is True
    assert r["plan"]["booking"] == {"kind": "cash", "settledBankSek": None, "bankFeeSek": 0}

  def test_refuses_a_foreign_invoice_with_no_rate_before_anything_is_booked(self) -> None:
    rateless = unbooked(total=100, remaining_amount=100, currency="EUR", exchange_rate=None)
    assert plan(rateless, tx(-1100), "cash") == {
      "ok": False,
      "code": "SI_FX_RATE_MISSING",
      "details": {"transaction_currency": "SEK", "invoice_currency": "EUR"},
    }
    assert plan(rateless, tx(-100, "EUR", -1100), "cash") == {
      "ok": False,
      "code": "SI_FX_RATE_MISSING",
      "details": {"transaction_currency": "EUR", "invoice_currency": "EUR"},
    }

  def test_clears_2440_for_an_invoice_booked_at_receipt_whatever_the_company_setting(self) -> None:
    r = plan(booked(), tx(-1000), "cash")
    assert r["ok"] is True
    assert r["plan"]["booking"]["kind"] == "clearing"
