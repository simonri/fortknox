"""Port of src/lib/reports/__tests__/credit-note-settlement.test.ts."""

from decimal import Decimal
from typing import Any

from api.reports.credit_note_settlement import credit_note_credit_used, outstanding_with_credit_used

type Row = dict[str, Any]


def link(**overrides: Any) -> Row:
  """The payment row linking a credit note's verifikat to a new invoice, dated on the verifikat's date."""
  return {
    "invoice_id": "inv-new",
    "journal_entry_id": "je-cn",
    "amount": Decimal(40000),
    "currency": "SEK",
    "payment_exchange_rate": None,
    "payment_date": "2026-09-01",
    "invoice": {"invoice_date": "2026-09-05"},
    **overrides,
  }


def credit_note(*links: Row, **overrides: Any) -> Row:
  """A kreditfaktura issued on a paid invoice, booked on its own verifikat."""
  return {
    "id": "cn",
    "total": Decimal(-40000),
    "currency": "SEK",
    "exchange_rate": None,
    "journal_entry_id": "je-cn",
    "credit_links": list(links),
    **overrides,
  }


class TestCreditNoteCreditUsed:
  def test_reads_nothing_from_rows_that_are_not_credit_notes_with_a_verifikat(self) -> None:
    rows = [
      {"id": "inv-1", "total": Decimal(1000), "journal_entry_id": "je-1", "credit_links": [link(journal_entry_id="je-1")]},
      {"id": "cn-unbooked", "total": Decimal(-500), "journal_entry_id": None, "credit_links": [link()]},
    ]
    assert credit_note_credit_used(rows) == {}

  def test_reads_the_credit_a_credit_notes_verifikat_paid_on_another_invoice(self) -> None:
    new = {"id": "inv-new", "total": Decimal(50000), "journal_entry_id": "je-new", "credit_links": None}
    assert credit_note_credit_used([credit_note(link()), new]) == {"cn": 40000}

  def test_adds_up_every_link_and_ignores_a_row_on_the_credit_note_itself(self) -> None:
    """The link refuses a second link to the same invoice only, so one verifikat can pay two invoices: both uses count."""
    note = credit_note(link(invoice_id="inv-a"), link(invoice_id="inv-b"), link(invoice_id="cn", amount=Decimal(5000)))
    assert credit_note_credit_used([note]) == {"cn": 80000}

  def test_never_reads_more_from_one_link_than_the_credit_note_holds(self) -> None:
    """7 123.46 kr at the yen credit note's rate is 100 000.06: conversion noise above its 100 000 credit."""
    note = credit_note(link(amount=Decimal("7123.46")), total=Decimal(-100000), currency="JPY", exchange_rate=Decimal("0.07123456"))
    assert credit_note_credit_used([note]) == {"cn": 100000}

  def test_counts_a_set_off_as_of_a_date_only_once_the_invoice_it_paid_exists(self) -> None:
    """Between the payment row's date (09-01) and the invoice's (09-05), 1510 still held the credit."""
    assert credit_note_credit_used([credit_note(link())], "2026-09-04") == {}
    assert credit_note_credit_used([credit_note(link())], "2026-09-05") == {"cn": 40000}

  def test_counts_a_set_off_as_of_a_date_from_the_payment_date_when_the_invoice_is_older(self) -> None:
    older = [credit_note(link(payment_date="2026-09-10", invoice={"invoice_date": "2026-08-01"}))]
    assert credit_note_credit_used(older, "2026-09-09") == {}
    assert credit_note_credit_used(older, "2026-09-10") == {"cn": 40000}

  def test_reads_the_kronor_fallback_for_a_foreign_invoice_as_the_whole_credit(self) -> None:
    """link_invoice_to_voucher settles a foreign invoice from a plain-SEK verifikat with all of its kronor."""
    note = credit_note(link(amount=Decimal(3500), currency="EUR", payment_exchange_rate=Decimal("11.428571")))
    assert credit_note_credit_used([note]) == {"cn": 40000}

  def test_converts_kronor_used_from_a_foreign_credit_note_at_its_rate(self) -> None:
    note = credit_note(link(amount=Decimal(5500)), total=Decimal(-1000), currency="EUR", exchange_rate=Decimal(11))
    assert credit_note_credit_used([note]) == {"cn": 500}

  def test_leaves_out_a_row_in_a_third_currency_it_cannot_read(self) -> None:
    note = credit_note(link(amount=Decimal(900), currency="USD"), total=Decimal(-1000), currency="EUR", exchange_rate=Decimal(11))
    assert credit_note_credit_used([note]) == {}

  def test_attributes_nothing_when_two_credit_notes_share_one_verifikat(self) -> None:
    shared = link(journal_entry_id="je-shared")
    notes = [
      credit_note(shared, id="cn-1", total=Decimal(-30000), journal_entry_id="je-shared"),
      credit_note(shared, id="cn-2", total=Decimal(-10000), journal_entry_id="je-shared"),
    ]
    assert credit_note_credit_used(notes) == {}

  def test_reads_each_credit_notes_own_links(self) -> None:
    notes = [credit_note(id=f"cn-{i}", total=Decimal(-100), journal_entry_id=f"je-{i}") for i in range(101)]
    notes[100]["credit_links"] = [link(journal_entry_id="je-100", amount=Decimal(100))]
    assert credit_note_credit_used(notes) == {"cn-100": 100}


class TestOutstandingWithCreditUsed:
  def test_returns_a_row_that_used_no_credit_untouched(self) -> None:
    assert outstanding_with_credit_used(Decimal("1234.565"), None) == Decimal("1234.565")
    assert outstanding_with_credit_used(Decimal(-40000), Decimal(0)) == -40000

  def test_settles_a_credit_note_used_in_full_at_zero(self) -> None:
    assert outstanding_with_credit_used(Decimal(-40000), Decimal(40000)) == 0

  def test_keeps_the_unused_rest_open(self) -> None:
    assert outstanding_with_credit_used(Decimal(-40000), Decimal(15000)) == -25000

  def test_shows_a_credit_used_twice_as_a_positive_amount_instead_of_hiding_it_at_zero(self) -> None:
    assert outstanding_with_credit_used(Decimal(-40000), Decimal(80000)) == 40000
