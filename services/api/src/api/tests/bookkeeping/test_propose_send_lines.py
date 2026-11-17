"""lib/bookkeeping/__tests__/propose-send-lines.test.ts: the send dialog's proposed registration rows (subject ported
early by bookkeeping.api.06). invoicing's and ledger's owner stubs the line builders call are faked with their TS
bodies while they are PortStubs (fake_invoice_owner_stubs)."""

from typing import Any

import pytest
from api.bookkeeping.propose_send_lines import propose_send_lines
from api.money import js_math_round
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_invoice_owner_stubs(monkeypatch)


def make_item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "inv-1",
    "description": "Konsulttjänst",
    "quantity": 1,
    "unit": "st",
    "unit_price": 10000,
    "line_total": 10000,
    "vat_rate": 25,
    "vat_amount": 2500,
    "sort_order": 0,
    "created_at": "2025-01-01",
    **overrides,
  }


def text_item(**overrides: Any) -> dict[str, Any]:
  return make_item(id="text-1", line_type="text", quantity=0, unit_price=0, line_total=0, vat_rate=0, vat_amount=0, **overrides)


def make_invoice_input(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "inv-1",
    "invoice_number": "2025-001",
    "total": 12500,
    "total_sek": None,
    "subtotal": 10000,
    "subtotal_sek": None,
    "vat_amount": 2500,
    "vat_amount_sek": None,
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "items": [make_item()],
    **overrides,
  }


def propose(**overrides: Any) -> list[dict[str, Any]]:
  return propose_send_lines({"invoice": make_invoice_input(**overrides), "entityType": "enskild_firma"})


def parse_float(value: str) -> float:
  """`parseFloat(x) || 0`."""
  try:
    return float(value)
  except ValueError:
    return 0.0


def side_total(lines: list[dict[str, Any]], key: str) -> float:
  total = 0.0
  for line in lines:
    total += parse_float(line[key])
  return total


def by_account(lines: list[dict[str, Any]], account: str) -> dict[str, Any]:
  return next(line for line in lines if line["account_number"] == account)


def test_single_vat_rate_debit_1510_credit_3001_credit_2611() -> None:
  lines = propose()
  assert len(lines) == 3
  # The server generator's own line texts (buildInvoiceRegistrationLines).
  assert lines[0] == {"account_number": "1510", "debit_amount": "12500", "credit_amount": "", "line_description": "Faktura 2025-001"}
  assert lines[1] == {"account_number": "3001", "debit_amount": "", "credit_amount": "10000", "line_description": "Försäljning faktura 2025-001"}
  assert lines[2] == {"account_number": "2611", "debit_amount": "", "credit_amount": "2500", "line_description": "Utgående moms 25% faktura 2025-001"}


def test_does_not_create_zero_value_revenue_rows_for_informational_invoice_items() -> None:
  lines = propose(items=[make_item(), text_item(description="Information shown on the invoice")])
  assert [line["account_number"] for line in lines] == ["1510", "3001", "2611"]
  assert not any(parse_float(line["debit_amount"]) == 0 and parse_float(line["credit_amount"]) == 0 for line in lines)


def test_ignores_informational_rows_when_selecting_the_legacy_invoice_vat_treatment() -> None:
  item = make_item()
  del item["vat_rate"]  # `vat_rate: undefined`
  lines = propose(items=[item, text_item()])
  assert [line["account_number"] for line in lines] == ["1510", "3001", "2611"]


def test_returns_no_booking_proposal_for_an_invoice_containing_only_informational_rows() -> None:
  assert propose(total=0, subtotal=0, vat_amount=0, items=[text_item()]) == []


def test_rejects_a_non_zero_invoice_containing_only_informational_rows() -> None:
  assert propose(items=[text_item()]) == []


def test_credit_note_uses_positive_amounts_on_the_reversed_sides() -> None:
  lines = propose(
    invoice_number="KR-2025-001",
    credited_invoice_id="invoice-1",
    total=-12500,
    subtotal=-10000,
    vat_amount=-2500,
    items=[make_item(quantity=-1, line_total=-10000, vat_amount=-2500)],
  )
  # The order and texts createCreditNoteJournalEntry books (buildCreditNoteLines).
  assert lines == [
    {"account_number": "3001", "debit_amount": "10000", "credit_amount": "", "line_description": "Kreditfaktura KR-2025-001"},
    {"account_number": "2611", "debit_amount": "2500", "credit_amount": "", "line_description": "Kreditfaktura KR-2025-001"},
    {"account_number": "1510", "debit_amount": "", "credit_amount": "12500", "line_description": "Kreditfaktura KR-2025-001"},
  ]


def test_credit_note_preview_reverses_the_rot_receivable_split() -> None:
  lines = propose(
    invoice_number="KR-2025-002",
    credited_invoice_id="invoice-2",
    total=-12500,
    subtotal=-10000,
    vat_amount=-2500,
    items=[make_item(quantity=-1, line_total=-10000, vat_amount=-2500, deduction_type="rot")],
  )
  # ROT is 30 % of the line total incl. moms (HUSFL 6-9 §§): 30 % x 12 500 = 3 750.
  assert by_account(lines, "1510")["credit_amount"] == "8750"
  assert by_account(lines, "1513")["credit_amount"] == "3750"
  assert side_total(lines, "debit_amount") == 12500
  assert side_total(lines, "credit_amount") == 12500


# dimensions propagation (PR7)

BAG = {"1": "KS01", "6": "P001"}


def test_every_proposed_line_carries_a_copy_of_the_invoice_default_bag() -> None:
  bag = dict(BAG)
  lines = propose(default_dimensions=bag)
  assert len(lines) == 3
  for line in lines:
    assert line["dimensions"] == bag
    assert line["dimensions"] is not bag
  assert lines[0]["dimensions"] is not lines[1]["dimensions"]


def test_mixed_rates_1510_and_both_revenue_and_both_vat_lines_carry_the_bag() -> None:
  items = [
    make_item(id="i1", vat_rate=25, line_total=8000, vat_amount=2000, unit_price=8000),
    make_item(id="i2", vat_rate=12, line_total=2000, vat_amount=240, unit_price=2000),
  ]
  lines = propose(total=12240, subtotal=10000, vat_amount=2240, items=items, default_dimensions=BAG)
  assert len(lines) == 5
  for line in lines:
    assert line["dimensions"] == BAG


def test_absent_or_empty_bag_no_dimensions_key_on_any_line() -> None:
  for line in propose():
    assert "dimensions" not in line
  for line in propose(default_dimensions={}):
    assert "dimensions" not in line


# foreign currency without an exchange rate


def test_returns_no_proposal_instead_of_relabelling_eur_amounts_as_kronor() -> None:
  assert propose(currency="EUR", exchange_rate=None) == []


def test_returns_no_proposal_for_a_zero_or_negative_rate() -> None:
  for rate in (0, -11.5):
    assert propose(currency="EUR", exchange_rate=rate) == []


def test_does_not_throw_it_runs_inside_a_use_memo_during_render() -> None:
  propose(currency="EUR", exchange_rate=None)


def test_eur_with_a_rate_proposes_converted_balanced_lines() -> None:
  lines = propose(
    currency="EUR",
    exchange_rate=11.5,
    subtotal=1000,
    vat_amount=250,
    total=1250,
    items=[make_item(line_total=1000, unit_price=1000, vat_rate=25, vat_amount=250)],
  )
  assert by_account(lines, "3001")["credit_amount"] == "11500"
  assert by_account(lines, "2611")["credit_amount"] == "2875"
  assert by_account(lines, "1510")["debit_amount"] == "14375"
  assert js_math_round(side_total(lines, "debit_amount") * 100) == js_math_round(side_total(lines, "credit_amount") * 100)


def test_sek_without_a_rate_is_unaffected() -> None:
  lines = propose(currency="SEK", exchange_rate=None)
  assert by_account(lines, "1510")["debit_amount"] == "12500"
  assert js_math_round(side_total(lines, "debit_amount") * 100) == js_math_round(side_total(lines, "credit_amount") * 100)


def test_still_proposes_from_invoice_level_sek_when_there_are_no_items() -> None:
  lines = propose(
    currency="EUR", exchange_rate=None, items=[], subtotal=1000, subtotal_sek=11500, vat_amount=250, vat_amount_sek=2875, total=1250, total_sek=14375
  )
  assert by_account(lines, "3001")["credit_amount"] == "11500"
  assert by_account(lines, "2611")["credit_amount"] == "2875"
  assert by_account(lines, "1510")["debit_amount"] == "14375"
