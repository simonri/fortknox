"""Port of src/lib/invoices/__tests__/batch-allocation-preview.test.ts (29 cases): the projection of the verifikat
match_batch_allocate posts. The expected rows are read off that function, not off the helper; reconciliation's
test_pg_match_batch_preview_parity.py pins the two against the real RPC."""

from decimal import Decimal as D
from typing import Any

import pytest
from api.invoices.batch_allocation_preview import build_batch_allocation_preview

INV_A = "aaaaaaaa-0000-4000-8000-000000000001"
INV_B = "bbbbbbbb-0000-4000-8000-000000000002"


def line(account: str, description: str, debit: Any, credit: Any) -> dict[str, Any]:
  return {"account_number": account, "description": description, "debit": debit, "credit": credit}


def customer(invoice_id: str, amount: Any) -> dict[str, Any]:
  return {"kind": "customer_invoice", "invoice_id": invoice_id, "amount": amount}


def supplier(invoice_id: str, amount: Any) -> dict[str, Any]:
  return {"kind": "supplier_invoice", "supplier_invoice_id": invoice_id, "amount": amount}


def sek(remaining: Any) -> dict[str, Any]:
  return {"currency": "SEK", "remaining_amount": remaining, "total": remaining}


def build(amount: Any, date: str, allocations: list[dict[str, Any]], invoices: dict[str, Any], **rows: Any) -> dict[str, Any]:
  return build_batch_allocation_preview(
    {"transaction": {"amount": amount, "date": date}, "bankAccount": "1930", "allocations": allocations, "invoices": invoices, **rows}
  )


def test_says_when_the_lines_it_projects_do_not_balance() -> None:
  cash_lines = {INV_A: [{"account_number": "3001", "debit_amount": 0, "credit_amount": 900}]}
  assert build(1000, "2026-07-31", [customer(INV_A, 1000)], {INV_A: sek(1000)}, cashLines=cash_lines)["balanced"] is False


def test_same_currency_customer_batch_credits_1510_per_invoice_in_id_order_and_debits_1930_for_the_whole_receipt() -> None:
  preview = build_batch_allocation_preview(
    {
      "transaction": {"amount": 88250, "date": "2026-07-31T00:00:00+00:00"},
      "bankAccount": "1930",
      # Deliberately out of id order: the RPC sorts by the id text.
      "allocations": [
        {"kind": "customer_invoice", "invoice_id": INV_B, "amount": 25750},
        {"kind": "customer_invoice", "invoice_id": INV_A, "amount": 62500},
      ],
      "invoices": {
        INV_A: {"currency": "SEK", "exchange_rate": None, "remaining_amount": 62500, "total": 62500},
        INV_B: {"currency": "SEK", "exchange_rate": None, "remaining_amount": 25750, "total": 25750},
      },
    }
  )
  assert preview == {
    "entry_date": "2026-07-31",
    "description": "Samlingsinbetalning 2026-07-31",
    "balanced": True,
    "fx": "none",
    "lines": [
      line("1510", "Kundfaktura 1 av 2", 0, 62500),
      line("1510", "Kundfaktura 2 av 2", 0, 25750),
      line("1930", "Inbetalning 2026-07-31", 88250, 0),
    ],
  }


def test_same_currency_supplier_batch_debits_2440_per_invoice_and_credits_1930_for_the_whole_payment() -> None:
  preview = build_batch_allocation_preview(
    {
      "transaction": {"amount": -3000, "date": "2026-08-05"},
      "bankAccount": "1930",
      "allocations": [
        {"kind": "supplier_invoice", "supplier_invoice_id": INV_A, "amount": 1000},
        {"kind": "supplier_invoice", "supplier_invoice_id": INV_B, "amount": 2000},
      ],
      "invoices": {
        INV_A: {"currency": "SEK", "remaining_amount": 1000, "total": 1000},
        INV_B: {"currency": "SEK", "remaining_amount": 2000, "total": 2000},
      },
    }
  )
  assert preview["description"] == "Samlingsbetalning 2026-08-05"
  assert preview["lines"] == [
    line("2440", "Leverantörsfaktura 1 av 2", 1000, 0),
    line("2440", "Leverantörsfaktura 2 av 2", 2000, 0),
    line("1930", "Utbetalning 2026-08-05", 0, 3000),
  ]
  assert preview["balanced"] is True
  assert preview["fx"] == "none"


def test_one_invoice_gets_the_single_invoice_wording_without_number_and_counterparty() -> None:
  # Feedback 708521: a batch of ONE invoice is not a samlingsbetalning.
  supplier = build_batch_allocation_preview(
    {
      "transaction": {"amount": -1250, "date": "2026-01-16"},
      "bankAccount": "1930",
      "allocations": [{"kind": "supplier_invoice", "supplier_invoice_id": INV_A, "amount": 1250}],
      "invoices": {INV_A: {"currency": "SEK", "remaining_amount": 1250, "total": 1250}},
    }
  )
  assert supplier["description"] == "Utbetalning leverantörsfaktura"

  customer = build_batch_allocation_preview(
    {
      "transaction": {"amount": 500, "date": "2026-06-05"},
      "bankAccount": "1930",
      "allocations": [{"kind": "customer_invoice", "invoice_id": INV_A, "amount": 500}],
      "invoices": {INV_A: {"currency": "SEK", "remaining_amount": 500, "total": 500}},
    }
  )
  assert customer["description"] == "Inbetalning kundfaktura"


def test_sub_krona_oresavrundning_clears_the_full_remaining_and_lands_the_residual_on_3740() -> None:
  # Customer paid 1 250 kr on a 1 250,40 kr invoice: short by 40 öre = Dr 3740.
  short = build_batch_allocation_preview(
    {
      "transaction": {"amount": 1250, "date": "2026-08-05"},
      "bankAccount": "1930",
      "allocations": [{"kind": "customer_invoice", "invoice_id": INV_A, "amount": 1250}],
      "invoices": {INV_A: {"currency": "SEK", "remaining_amount": 1250.4, "total": 1250.4}},
    }
  )
  assert short["lines"] == [
    line("1510", "Kundfaktura 1 av 1", 0, D("1250.4")),
    line("3740", "Öresavrundning", D("0.4"), 0),
    line("1930", "Inbetalning 2026-08-05", 1250, 0),
  ]
  assert short["balanced"] is True

  # Supplier paid 1 250 kr on a 1 249,60 kr bill: 40 öre more than owed = Dr 3740.
  over = build_batch_allocation_preview(
    {
      "transaction": {"amount": -1250, "date": "2026-08-05"},
      "bankAccount": "1930",
      "allocations": [{"kind": "supplier_invoice", "supplier_invoice_id": INV_A, "amount": 1250}],
      "invoices": {INV_A: {"currency": "SEK", "remaining_amount": 1249.6, "total": 1249.6}},
    }
  )
  assert over["lines"] == [
    line("2440", "Leverantörsfaktura 1 av 1", D("1249.6"), 0),
    line("3740", "Öresavrundning", D("0.4"), 0),
    line("1930", "Utbetalning 2026-08-05", 0, 1250),
  ]
  assert over["balanced"] is True


def test_cross_currency_customer_batch_with_a_booked_rate_credits_1510_at_booked_sek_and_the_difference_on_7960_or_3960() -> None:
  # Booked 1 000 EUR at 11,20 = 11 200 kr; bank credited 11 000 kr: loss 200 kr.
  loss = build_batch_allocation_preview(
    {
      "transaction": {"amount": 11000, "date": "2026-08-05"},
      "bankAccount": "1930",
      "allocations": [{"kind": "customer_invoice", "invoice_id": INV_A, "amount": 11000}],
      "invoices": {INV_A: {"currency": "EUR", "exchange_rate": 11.2, "remaining_amount": 1000, "total": 1000}},
    }
  )
  assert loss["fx"] == "included"
  assert loss["lines"] == [
    line("1510", "Kundfaktura 1 av 1 (EUR)", 0, 11200),
    line("7960", "Valutakursförlust", 200, 0),
    line("1930", "Inbetalning 2026-08-05", 11000, 0),
  ]
  assert loss["balanced"] is True

  # Bank credited 11 350 kr on the same booking: gain 150 kr.
  gain = build_batch_allocation_preview(
    {
      "transaction": {"amount": 11350, "date": "2026-08-05"},
      "bankAccount": "1930",
      "allocations": [{"kind": "customer_invoice", "invoice_id": INV_A, "amount": 11350}],
      "invoices": {INV_A: {"currency": "EUR", "exchange_rate": 11.2, "remaining_amount": 1000, "total": 1000}},
    }
  )
  assert gain["lines"][1] == line("3960", "Valutakursvinst", 0, 150)
  assert gain["balanced"] is True


def test_cross_currency_supplier_batch_mirrors_the_polarity_paying_less_than_booked_is_a_gain() -> None:
  preview = build_batch_allocation_preview(
    {
      "transaction": {"amount": -11000, "date": "2026-08-05"},
      "bankAccount": "1930",
      "allocations": [{"kind": "supplier_invoice", "supplier_invoice_id": INV_A, "amount": 11000}],
      "invoices": {INV_A: {"currency": "EUR", "exchange_rate": 11.2, "remaining_amount": 1000, "total": 1000}},
    }
  )
  assert preview["lines"] == [
    line("2440", "Leverantörsfaktura 1 av 1 (EUR)", 11200, 0),
    line("3960", "Valutakursvinst", 0, 200),
    line("1930", "Utbetalning 2026-08-05", 0, 11000),
  ]
  assert preview["balanced"] is True


def test_cross_currency_invoice_without_a_usable_rate_shows_the_allocation_and_defers_the_fx_leg_to_commit() -> None:
  preview = build_batch_allocation_preview(
    {
      "transaction": {"amount": 11000, "date": "2026-08-05"},
      "bankAccount": "1930",
      "allocations": [{"kind": "customer_invoice", "invoice_id": INV_A, "amount": 11000}],
      "invoices": {INV_A: {"currency": "EUR", "exchange_rate": None, "remaining_amount": 1000, "total": 1000}},
    }
  )
  assert preview["fx"] == "computed_at_commit"
  assert preview["lines"][0] == line("1510", "Kundfaktura 1 av 1 (EUR)", 0, 11000)


def test_an_invoice_row_the_caller_did_not_fetch_falls_back_to_the_allocation_amount() -> None:
  preview = build_batch_allocation_preview(
    {
      "transaction": {"amount": 500, "date": "2026-08-05"},
      "bankAccount": "1930",
      "allocations": [{"kind": "customer_invoice", "invoice_id": INV_A, "amount": 500}],
      "invoices": {},
    }
  )
  assert preview["lines"][0] == line("1510", "Kundfaktura 1 av 1", 0, 500)
  assert preview["balanced"] is True


def test_rejects_allocations_that_do_not_sum_to_the_transaction_like_the_rpc_does() -> None:
  with pytest.raises(ValueError, match="must equal the transaction amount"):
    build_batch_allocation_preview(
      {
        "transaction": {"amount": 1000, "date": "2026-08-05"},
        "bankAccount": "1930",
        "allocations": [{"kind": "customer_invoice", "invoice_id": INV_A, "amount": 900}],
        "invoices": {INV_A: {"currency": "SEK", "remaining_amount": 900, "total": 900}},
      }
    )


def test_rejects_a_batch_that_mixes_kinds_or_is_empty() -> None:
  with pytest.raises(ValueError, match="one kind"):
    build_batch_allocation_preview(
      {
        "transaction": {"amount": 1000, "date": "2026-08-05"},
        "bankAccount": "1930",
        "allocations": [
          {"kind": "customer_invoice", "invoice_id": INV_A, "amount": 500},
          {"kind": "supplier_invoice", "supplier_invoice_id": INV_B, "amount": 500},
        ],
        "invoices": {},
      }
    )
  with pytest.raises(ValueError, match="must not be empty"):
    build_batch_allocation_preview({"transaction": {"amount": 1000, "date": "2026-08-05"}, "bankAccount": "1930", "allocations": [], "invoices": {}})


def test_books_the_bank_leg_on_the_account_the_caller_resolved_never_a_hardcoded_1930() -> None:
  # Issue #3097: the RPC books the bank leg on the row's own cash account.
  supplier = build_batch_allocation_preview(
    {
      "transaction": {"amount": -3000, "date": "2026-09-25"},
      "bankAccount": "1931",
      "allocations": [
        {"kind": "supplier_invoice", "supplier_invoice_id": INV_A, "amount": 1000},
        {"kind": "supplier_invoice", "supplier_invoice_id": INV_B, "amount": 2000},
      ],
      "invoices": {
        INV_A: {"currency": "SEK", "remaining_amount": 1000, "total": 1000},
        INV_B: {"currency": "SEK", "remaining_amount": 2000, "total": 2000},
      },
    }
  )
  assert supplier["lines"][-1] == line("1931", "Utbetalning 2026-09-25", 0, 3000)
  assert not any(entry["account_number"] == "1930" for entry in supplier["lines"])
  assert supplier["balanced"] is True

  customer = build_batch_allocation_preview(
    {
      "transaction": {"amount": 500, "date": "2026-09-25"},
      "bankAccount": "1931",
      "allocations": [{"kind": "customer_invoice", "invoice_id": INV_A, "amount": 500}],
      "invoices": {INV_A: {"currency": "SEK", "remaining_amount": 500, "total": 500}},
    }
  )
  assert customer["lines"][-1] == line("1931", "Inbetalning 2026-09-25", 500, 0)


class TestIssueVerifikatBookedTheOresavrundning:
  """#119: the issue verifikat put 1510 at the rounded "Att betala" and the öre on 3740; carried_sek is what 1510 carries."""

  def _customer(self, amount: Any, remaining: Any, carried: Any) -> dict[str, Any]:
    return build(amount, "2026-08-05", [customer(INV_A, amount)], {INV_A: {**sek(remaining), "carried_sek": carried}})

  def test_rounded_down_paid_the_rounded_amount_credits_1510_what_it_carries_and_no_3740(self) -> None:
    preview = self._customer(12500, 12500.25, 12500)
    assert preview["lines"] == [line("1510", "Kundfaktura 1 av 1", 0, 12500), line("1930", "Inbetalning 2026-08-05", 12500, 0)]
    assert preview["balanced"] is True

  def test_rounded_up_paid_the_rounded_amount_credits_1510_what_it_carries_and_no_3740(self) -> None:
    preview = self._customer(5000, 4999.75, 5000)
    assert preview["lines"] == [line("1510", "Kundfaktura 1 av 1", 0, 5000), line("1930", "Inbetalning 2026-08-05", 5000, 0)]

  def test_paid_the_exact_total_credits_1510_what_it_carries_and_3740_the_ore_back(self) -> None:
    preview = self._customer(12500.25, 12500.25, 12500)
    assert preview["lines"] == [
      line("1510", "Kundfaktura 1 av 1", 0, 12500),
      line("3740", "Öresavrundning", 0, D("0.25")),
      line("1930", "Inbetalning 2026-08-05", D("12500.25"), 0),
    ]
    assert preview["balanced"] is True

  def test_a_part_payment_clears_its_own_kronor(self) -> None:
    preview = self._customer(5000, 12500.25, 12500)
    assert preview["lines"][0] == line("1510", "Kundfaktura 1 av 1", 0, 5000)
    assert len(preview["lines"]) == 2

  def test_without_a_ledger_figure_the_whole_remainder_as_before(self) -> None:
    preview = self._customer(12500, 12500.25, None)
    assert preview["lines"] == [
      line("1510", "Kundfaktura 1 av 1", 0, D("12500.25")),
      line("3740", "Öresavrundning", D("0.25"), 0),
      line("1930", "Inbetalning 2026-08-05", 12500, 0),
    ]


def test_a_foreign_invoice_clears_what_the_ledger_carries_not_the_remainder_at_the_rate() -> None:
  # 176.70 EUR at 11.123 is 1965.43; the registration left 1965.44 on 1510.
  invoice = {"currency": "EUR", "exchange_rate": 11.123, "remaining_amount": 176.7, "total": 176.7, "carried_sek": 1965.44}
  preview = build(1970, "2026-08-05", [customer(INV_A, 1970)], {INV_A: invoice})
  assert [(entry["account_number"], entry["debit"], entry["credit"]) for entry in preview["lines"]] == [
    ("1510", 0, D("1965.44")),
    ("3960", 0, D("4.56")),
    ("1930", 1970, 0),
  ]


def test_rounds_a_foreign_invoice_the_way_the_rpc_does_30_eur_at_10_9455_is_328_37() -> None:
  invoice = {"currency": "EUR", "exchange_rate": 10.9455, "remaining_amount": 30, "total": 30}
  first = build(328, "2026-08-05", [customer(INV_A, 328)], {INV_A: invoice})["lines"][0]
  assert (first["account_number"], first["credit"]) == ("1510", D("328.37"))


class TestFeeRows:
  """Issue #131: fee rows follow the invoices' lines as debits, before the bank leg, on both sides."""

  INVOICES = {INV_A: sek(6000), INV_B: sek(4000)}

  def test_a_payout_net_of_the_fee_every_invoice_in_full_on_1510_the_fee_on_6570_the_bank_leg_what_arrived(self) -> None:
    fees = [{"account": "6570", "amount": 1500, "description": " Booking-avgift juni "}]
    preview = build(8500, "2026-06-30", [customer(INV_A, 6000), customer(INV_B, 4000)], self.INVOICES, fees=fees)
    assert preview["lines"] == [
      line("1510", "Kundfaktura 1 av 2", 0, 6000),
      line("1510", "Kundfaktura 2 av 2", 0, 4000),
      line("6570", "Booking-avgift juni", 1500, 0),
      line("1930", "Inbetalning 2026-06-30", 8500, 0),
    ]
    assert preview["balanced"] is True

  def test_a_payment_the_bank_added_a_fee_to_debits_2440_and_the_fee_and_credits_the_bank_for_both(self) -> None:
    fees = [{"account": "6570", "amount": 30}, {"account": "6570", "amount": 20.004}]
    preview = build(-10050, "2026-06-30", [supplier(INV_A, 6000), supplier(INV_B, 4000)], self.INVOICES, fees=fees)
    assert preview["lines"][2:] == [
      line("6570", "Avgift betaltjänst", 30, 0),
      line("6570", "Avgift betaltjänst", 20, 0),
      line("1930", "Utbetalning 2026-06-30", 0, 10050),
    ]
    assert preview["balanced"] is True

  def test_refuses_invoices_that_do_not_meet_the_row_once_the_fees_are_counted_like_the_rpc_does(self) -> None:
    fees = [{"account": "6570", "amount": 100}]
    build(5900, "2026-06-30", [customer(INV_A, 6000)], self.INVOICES, fees=fees)
    # The fee withheld from a payout never adds to it.
    for amount in (6000, 6100):
      with pytest.raises(ValueError, match="must equal the transaction amount"):
        build(amount, "2026-06-30", [customer(INV_A, 6000)], self.INVOICES, fees=fees)


class TestSupplierDebtRows:
  """crm#1954: a supplier payment's rest pays invoices registered in the bookkeeping kept before, a debit on 2440 after
  the fee rows, before the bank leg."""

  INVOICES = {INV_A: sek(6000), INV_B: sek(4000)}
  ALLOCATIONS = [supplier(INV_A, 6000), supplier(INV_B, 4000)]

  def test_debits_2440_per_invoice_the_fee_then_the_old_debt_and_credits_the_bank_for_all_of_it(self) -> None:
    preview = build(
      -28546.5,
      "2026-11-18",
      self.ALLOCATIONS,
      self.INVOICES,
      fees=[{"account": "6570", "amount": 25}],
      supplierDebts=[{"account": "2440", "amount": 18521.5, "description": " Fakturor från tidigare system "}],
    )
    assert preview["lines"] == [
      line("2440", "Leverantörsfaktura 1 av 2", 6000, 0),
      line("2440", "Leverantörsfaktura 2 av 2", 4000, 0),
      line("6570", "Avgift betaltjänst", 25, 0),
      line("2440", "Fakturor från tidigare system", D("18521.5"), 0),
      line("1930", "Utbetalning 2026-11-18", 0, D("28546.5")),
    ]
    assert preview["balanced"] is True

  def test_one_invoice_with_a_debt_row_is_a_samlingsbetalning_with_the_default_text(self) -> None:
    preview = build(-10000, "2026-11-18", self.ALLOCATIONS[1:], self.INVOICES, supplierDebts=[{"account": "2440", "amount": 6000}])
    assert preview["description"] == "Samlingsbetalning 2026-11-18"
    assert preview["lines"][1] == line("2440", "Leverantörsskuld från tidigare bokföring", 6000, 0)

  def test_refuses_a_row_the_debt_rows_do_not_meet_and_debt_rows_on_a_customer_batch(self) -> None:
    with pytest.raises(ValueError, match="must equal the transaction amount"):
      build(-10000, "2026-11-18", self.ALLOCATIONS, self.INVOICES, supplierDebts=[{"account": "2440", "amount": 1}])
    with pytest.raises(ValueError, match="supplier invoices only"):
      build(10000, "2026-11-18", [customer(INV_A, 6000)], self.INVOICES, supplierDebts=[{"account": "2440", "amount": 4000}])


class TestCustomerReceivableRows:
  """A deposit's rest pays invoices issued in the bookkeeping kept before, a credit on 1510 after the fee rows, before the
  bank leg."""

  INVOICES = {INV_A: sek(3000), INV_B: sek(1000)}

  def test_credits_1510_for_the_invoice_then_the_old_receivable_and_debits_the_bank_for_the_whole_deposit(self) -> None:
    receivables = [{"account": "1510", "amount": 1250, "description": " Faktura 9001 "}]
    preview = build(4250, "2026-11-24", [customer(INV_A, 3000)], self.INVOICES, customerReceivables=receivables)
    assert preview["lines"] == [
      line("1510", "Kundfaktura 1 av 1", 0, 3000),
      line("1510", "Faktura 9001", 0, 1250),
      line("1930", "Inbetalning 2026-11-24", 4250, 0),
    ]
    assert preview["description"] == "Samlingsinbetalning 2026-11-24"
    assert preview["balanced"] is True

  def test_with_a_payout_fee_the_invoices_less_the_fee_plus_the_receivable_the_default_text(self) -> None:
    preview = build(
      8975,
      "2026-11-24",
      [customer(INV_A, 3000), customer(INV_B, 1000)],
      self.INVOICES,
      fees=[{"account": "6570", "amount": 25}],
      customerReceivables=[{"account": "1510", "amount": 5000}],
    )
    assert preview["lines"][2:] == [
      line("6570", "Avgift betaltjänst", 25, 0),
      line("1510", "Kundfordran från tidigare bokföring", 0, 5000),
      line("1930", "Inbetalning 2026-11-24", 8975, 0),
    ]
    assert preview["balanced"] is True

  def test_refuses_a_deposit_the_receivable_rows_do_not_meet_and_receivable_rows_on_a_supplier_batch(self) -> None:
    with pytest.raises(ValueError, match="must equal the transaction amount"):
      build(4250, "2026-11-24", [customer(INV_A, 3000)], self.INVOICES, customerReceivables=[{"account": "1510", "amount": 1}])
    with pytest.raises(ValueError, match="customer invoices only"):
      build(-4250, "2026-11-24", [supplier(INV_A, 3000)], self.INVOICES, customerReceivables=[{"account": "1510", "amount": 1250}])


def test_books_each_unbooked_invoices_revenue_moms_and_oresavrundning_in_place_of_1510_and_the_one_bank_leg() -> None:
  # Kontantmetoden cash lines (crm#1539).
  def credit(account: str, amount: Any) -> dict[str, Any]:
    return {"account_number": account, "debit_amount": 0, "credit_amount": amount}

  preview = build(
    1063,
    "2026-10-28",
    [customer(INV_B, 563), customer(INV_A, 500)],
    {INV_A: {**sek(500), "total": 1000}, INV_B: {**sek(562.5), "total": 1125}},
    cashLines={INV_A: [credit("3001", 400), credit("2611", 100)], INV_B: [credit("3001", 450), credit("2611", 112.5), credit("3740", 0.5)]},
  )
  # Sorted by invoice id as the RPC sorts; no 1510 line at all.
  assert preview["lines"] == [
    line("3001", "Kundfaktura 1 av 2", 0, 400),
    line("2611", "Kundfaktura 1 av 2", 0, 100),
    line("3001", "Kundfaktura 2 av 2", 0, 450),
    line("2611", "Kundfaktura 2 av 2", 0, D("112.5")),
    line("3740", "Kundfaktura 2 av 2", 0, D("0.5")),
    line("1930", "Inbetalning 2026-10-28", 1063, 0),
  ]
  assert preview["balanced"] is True
  assert preview["description"] == "Samlingsinbetalning 2026-10-28"
