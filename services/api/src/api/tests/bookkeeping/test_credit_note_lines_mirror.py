"""Port of src/lib/bookkeeping/__tests__/credit-note-lines-mirror.test.ts (5 cases, 16 runs).

A full kreditfaktura is the original turned around (accounted#58): the credit note every door writes
(build_credit_note_fields + build_credit_note_item) books, through build_credit_note_lines, each of the original's
registration lines on the other side. The original and its credit then net to zero on every account and dimension
cell, a row that reduces the sale (a rabatt, an öresavrundning downwards) included.

The subjects are invoice-lines.ts (bookkeeping.delta.21) and build-credit-note(-item).ts (invoicing.delta.13) at
f55bc8614: a case that needs the turned-around credit note waits for both owners (strict xfail until both close).
"""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.invoice_lines import build_credit_note_lines, build_invoice_registration_lines
from api.dimensions.resolver import dimensions_bag_key
from api.invoices.build_credit_note import build_credit_note_fields, build_credit_note_item
from api.money import round_ore
from api.tests.port_manifest import behind_pin

INVOICE_LINES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-lines.ts", "buildCreditNoteLines turns each row around (accounted#58)")
CREDIT_NOTE_ITEM_HEAD = behind_pin("files", "src/lib/invoices/build-credit-note-item.ts", "a credit note row is the original row negated")
CREDIT_NOTE_HEAD = behind_pin("files", "src/lib/invoices/build-credit-note.ts", "the credit note header is the original's negated")


def _d(value: Any) -> Decimal:
  return Decimal(str(value))


def row(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "row-1",
    "invoice_id": "inv-1",
    "sort_order": 0,
    "description": "Konsulttjänst",
    "quantity": 1,
    "unit": "st",
    "unit_price": 1000,
    "line_total": 1000,
    "vat_rate": 25,
    "vat_amount": 250,
    "created_at": "2026-09-01",
    **overrides,
  }


def original(items: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
  """An issued original whose header is what its rows add up to."""
  subtotal = round_ore(sum((_d(item["line_total"]) for item in items), Decimal(0)))
  vat = round_ore(sum((_d(item.get("vat_amount") or 0) for item in items), Decimal(0)))
  return {
    "id": "inv-1",
    "invoice_number": "F-1",
    "invoice_date": "2026-09-15",
    "status": "sent",
    "document_type": "invoice",
    "currency": "SEK",
    "exchange_rate": None,
    "subtotal": subtotal,
    "subtotal_sek": None,
    "vat_amount": vat,
    "vat_amount_sek": None,
    "total": round_ore(subtotal + vat),
    "total_sek": None,
    "vat_treatment": "standard_25",
    "credited_invoice_id": None,
    "default_dimensions": {"6": "P1"},
    "items": items,
    **overrides,
  }


def credit_note_of(source: dict[str, Any]) -> dict[str, Any]:
  """The credit note exactly as createCreditNoteDraft writes it."""
  return {
    **source,
    **build_credit_note_fields(source, original_reference="F-1", reason=None, today="2026-10-19"),
    "id": "cn-1",
    "invoice_number": "KR-F-1",
    "items": [{**item, **build_credit_note_item("cn-1", item)} for item in source.get("items") or []],
  }


def net(*entries: list[dict[str, Any]]) -> dict[str, Decimal]:
  """Net (debit - credit) per account and dimension cell, zero cells dropped."""
  cells: dict[str, Decimal] = {}
  for lines in entries:
    for line in lines:
      key = f"{line['account_number']} {dimensions_bag_key(line.get('dimensions') or {})}"
      cells[key] = round_ore(cells.get(key, Decimal(0)) + _d(line["debit_amount"]) - _d(line["credit_amount"]))
  return {key: amount for key, amount in cells.items() if amount != 0}


def sides(lines: list[dict[str, Any]]) -> list[tuple[str, Decimal, Decimal]]:
  return [(line["account_number"], _d(line["debit_amount"]), _d(line["credit_amount"])) for line in lines]


SCENARIOS: list[tuple[str, dict[str, Any]]] = [
  (
    "a rabatt row on the same account",
    original([row(), row(id="r", unit_price=-100, line_total=-100, vat_amount=-25)]),
  ),
  (
    "a rabatt row on its own account",
    original(
      [
        row(revenue_account="3041"),
        row(id="r", revenue_account="3730", quantity=-1, unit_price=200, line_total=-200, vat_amount=-50),
      ]
    ),
  ),
  (
    "an öresavrundning row downwards",
    original(
      [
        row(line_total=Decimal("999.6"), unit_price=Decimal("999.6"), vat_amount=Decimal("249.9")),
        row(id="r", revenue_account="3740", vat_rate=0, unit_price=Decimal("-0.5"), line_total=Decimal("-0.5"), vat_amount=0),
      ]
    ),
  ),
  (
    "two rates, a negative row at 12 %, item dimensions",
    original(
      [
        row(dimensions={"1": "K1"}),
        row(id="b", vat_rate=12, unit_price=500, line_total=500, vat_amount=60, dimensions={"1": "K2"}),
        row(id="c", vat_rate=12, unit_price=-50, line_total=-50, vat_amount=-6, dimensions={"1": "K2"}),
      ]
    ),
  ),
  (
    "ROT on the labour and a rabatt on the material",
    original(
      [
        row(revenue_account="3041", quantity=10, line_total=10000, vat_amount=2500, deduction_type="rot", deduction_amount=3750),
        row(id="m", unit_price=2000, line_total=2000, vat_amount=500),
        row(id="r", unit_price=-300, line_total=-300, vat_amount=-75),
      ],
      deduction_total=3750,
    ),
  ),
  (
    "EUR with a rabatt row",
    original(
      [row(unit_price=100, line_total=100, vat_amount=25), row(id="r", unit_price=-10, line_total=-10, vat_amount=Decimal("-2.5"))],
      currency="EUR",
      exchange_rate=Decimal("11.42"),
      total_sek=Decimal("1284.75"),
    ),
  ),
  ("no rows: the header fallback", original([], subtotal=900, vat_amount=225, total=1125)),
]

# Every scenario with a negative row books it twice before the fix; the header fallback alone already nets out.
_MIRRORED = {"no rows: the header fallback"}


def _scenario(name: str, source: dict[str, Any]) -> Any:
  if name in _MIRRORED:
    return pytest.param(name, source, id=name)
  return pytest.param(name, source, id=name, marks=[INVOICE_LINES_HEAD, CREDIT_NOTE_ITEM_HEAD, CREDIT_NOTE_HEAD])


class TestBuildCreditNoteLinesTurnsTheOriginalAround:
  @pytest.mark.parametrize(("name", "source"), [_scenario(name, source) for name, source in SCENARIOS])
  def test_the_original_and_its_credit_note_net_to_zero_on_every_cell(self, name: str, source: dict[str, Any]) -> None:
    registration = build_invoice_registration_lines(source, "aktiebolag")
    credit = build_credit_note_lines(credit_note_of(source), "aktiebolag", "A-1")

    assert net(registration, credit) == {}
    for line in credit:
      assert _d(line["debit_amount"]) >= 0
      assert _d(line["credit_amount"]) >= 0

  @pytest.mark.parametrize(("name", "source"), [_scenario(name, source) for name, source in SCENARIOS if source["currency"] == "SEK"])
  def test_1510_takes_off_what_the_credit_note_says_it_credits(self, name: str, source: dict[str, Any]) -> None:
    credit_note = credit_note_of(source)
    credit = build_credit_note_lines(credit_note, "aktiebolag")
    rows = credit_note.get("items") or []
    rows_total = round_ore(sum((_d(item["line_total"]) + _d(item.get("vat_amount") or 0) for item in rows), Decimal(0)))
    if rows:
      assert rows_total == _d(credit_note["total"])
    receivable = sum(
      (_d(line["credit_amount"]) - _d(line["debit_amount"]) for line in credit if line["account_number"] in ("1510", "1513")),
      Decimal(0),
    )
    assert round_ore(receivable) == -_d(credit_note["total"])

  @INVOICE_LINES_HEAD
  @CREDIT_NOTE_ITEM_HEAD
  @CREDIT_NOTE_HEAD
  def test_the_reported_case_credits_900_revenue_225_moms_and_1125_on_1510(self) -> None:
    credit = build_credit_note_lines(credit_note_of(SCENARIOS[0][1]), "aktiebolag")
    assert sides(credit) == [("3001", 900, 0), ("2611", 225, 0), ("1510", 0, 1125)]

  @INVOICE_LINES_HEAD
  @CREDIT_NOTE_ITEM_HEAD
  @CREDIT_NOTE_HEAD
  def test_a_rabatt_on_its_own_account_is_credited_back_there_not_debited_a_second_time(self) -> None:
    credit = build_credit_note_lines(credit_note_of(SCENARIOS[1][1]), "aktiebolag")
    assert sides(credit) == [("3041", 1000, 0), ("3730", 0, 200), ("2611", 200, 0), ("1510", 0, 1000)]

  def test_a_credit_note_stored_before_the_fix_books_as_it_always_did(self) -> None:
    # Rows written with -Math.abs: the verifikat follows the stored rows.
    stored = {
      **credit_note_of(SCENARIOS[1][1]),
      "items": [
        row(revenue_account="3041", quantity=-1, line_total=-1000, vat_amount=-250),
        row(id="r", revenue_account="3730", quantity=-1, unit_price=200, line_total=-200, vat_amount=-50),
      ],
    }
    assert sides(build_credit_note_lines(stored, "aktiebolag")) == [("3041", 1000, 0), ("3730", 200, 0), ("2611", 300, 0), ("1510", 0, 1500)]
