"""Port of src/lib/invoices/__tests__/batch-allocation-preview.test.ts (11 cases): the projection of the verifikat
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


def test_same_currency_customer_batch_credits_1510_per_invoice_in_id_order_and_debits_1930_for_the_whole_receipt() -> None:
  preview = build_batch_allocation_preview(
    {
      "transaction": {"amount": 88250, "currency": "SEK", "date": "2026-07-31T00:00:00+00:00"},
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
      "transaction": {"amount": -3000, "currency": "SEK", "date": "2026-08-05"},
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
      "transaction": {"amount": -1250, "currency": "SEK", "date": "2026-01-16"},
      "bankAccount": "1930",
      "allocations": [{"kind": "supplier_invoice", "supplier_invoice_id": INV_A, "amount": 1250}],
      "invoices": {INV_A: {"currency": "SEK", "remaining_amount": 1250, "total": 1250}},
    }
  )
  assert supplier["description"] == "Utbetalning leverantörsfaktura"

  customer = build_batch_allocation_preview(
    {
      "transaction": {"amount": 500, "currency": "SEK", "date": "2026-06-05"},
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
      "transaction": {"amount": 1250, "currency": "SEK", "date": "2026-08-05"},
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
      "transaction": {"amount": -1250, "currency": "SEK", "date": "2026-08-05"},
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
      "transaction": {"amount": 11000, "currency": "SEK", "date": "2026-08-05"},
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
      "transaction": {"amount": 11350, "currency": "SEK", "date": "2026-08-05"},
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
      "transaction": {"amount": -11000, "currency": "SEK", "date": "2026-08-05"},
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
      "transaction": {"amount": 11000, "currency": "SEK", "date": "2026-08-05"},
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
      "transaction": {"amount": 500, "currency": "SEK", "date": "2026-08-05"},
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
        "transaction": {"amount": 1000, "currency": "SEK", "date": "2026-08-05"},
        "bankAccount": "1930",
        "allocations": [{"kind": "customer_invoice", "invoice_id": INV_A, "amount": 900}],
        "invoices": {INV_A: {"currency": "SEK", "remaining_amount": 900, "total": 900}},
      }
    )


def test_rejects_a_batch_that_mixes_kinds_or_is_empty() -> None:
  with pytest.raises(ValueError, match="one kind"):
    build_batch_allocation_preview(
      {
        "transaction": {"amount": 1000, "currency": "SEK", "date": "2026-08-05"},
        "bankAccount": "1930",
        "allocations": [
          {"kind": "customer_invoice", "invoice_id": INV_A, "amount": 500},
          {"kind": "supplier_invoice", "supplier_invoice_id": INV_B, "amount": 500},
        ],
        "invoices": {},
      }
    )
  with pytest.raises(ValueError, match="must not be empty"):
    build_batch_allocation_preview(
      {"transaction": {"amount": 1000, "currency": "SEK", "date": "2026-08-05"}, "bankAccount": "1930", "allocations": [], "invoices": {}}
    )


def test_books_the_bank_leg_on_the_account_the_caller_resolved_never_a_hardcoded_1930() -> None:
  # Issue #3097: the RPC books the bank leg on the row's own cash account.
  supplier = build_batch_allocation_preview(
    {
      "transaction": {"amount": -3000, "currency": "SEK", "date": "2026-09-25"},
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
      "transaction": {"amount": 500, "currency": "SEK", "date": "2026-09-25"},
      "bankAccount": "1931",
      "allocations": [{"kind": "customer_invoice", "invoice_id": INV_A, "amount": 500}],
      "invoices": {INV_A: {"currency": "SEK", "remaining_amount": 500, "total": 500}},
    }
  )
  assert customer["lines"][-1] == line("1931", "Inbetalning 2026-09-25", 500, 0)
