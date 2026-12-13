"""lib/bookkeeping/__tests__/invoice-cash-partial-lines.test.ts: kontantmetoden partial payments. buildInvoiceCashPartialLines
books one installment of a never-booked customer invoice, revenue and utgående moms per rate in proportion to the amount
received. The installments must add up to exactly what one payment of the whole invoice books (buildInvoiceCashLines),
per account and dimension bag, to the öre, however the invoice is split.

buildInvoiceCashPartialLines is invoice-lines.ts at f55bc8614 (bookkeeping.delta.21): every case is behind the pin. It is
called as the TS calls it, `(invoice, entity_type, {priorPaid, amount}, customer_name, settlement)`, and its result read
with the TS's keys (ok, reason, lines, settles, paidAfter, description, recognisedBefore).
"""

import importlib
import json
import math
from collections.abc import Callable
from typing import Any

import pytest
from api.bookkeeping.invoice_lines import build_credit_note_lines, build_invoice_cash_lines
from api.invoices.build_credit_note import build_credit_note_item
from api.money import round_ore_double, to_double
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs
from api.tests.port_manifest import behind_pin

INVOICE_LINES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-lines.ts", "buildInvoiceCashPartialLines")

pytestmark = INVOICE_LINES_HEAD


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_invoice_owner_stubs(monkeypatch)


def build_invoice_cash_partial_lines(*args: Any) -> dict[str, Any]:
  return importlib.import_module("api.bookkeeping.invoice_lines").build_invoice_cash_partial_lines(*args)


def item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "inv-1",
    "description": "Konsulttjänst",
    "quantity": 1,
    "unit": "st",
    "unit_price": 987.65,
    "line_total": 987.65,
    "vat_rate": 25,
    "vat_amount": 246.91,
    "sort_order": 0,
    "created_at": "2026-09-01",
    **overrides,
  }


def invoice_with(items: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
  subtotal = round_ore_double(sum((to_double(i["line_total"]) for i in items), 0.0))
  vat = round_ore_double(sum((to_double(i.get("vat_amount") or 0) for i in items), 0.0))
  return {
    "id": "inv-1",
    "invoice_number": "2026-042",
    "total": round_ore_double(subtotal + vat),
    "total_sek": None,
    "subtotal": subtotal,
    "subtotal_sek": None,
    "vat_amount": vat,
    "vat_amount_sek": None,
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "deduction_total": 0,
    "items": items,
    **overrides,
  }


def single_rate() -> dict[str, Any]:
  """987,65 + 246,91 moms = 1 234,56."""
  return invoice_with([item()])


def mixed_rates() -> dict[str, Any]:
  """25 %: 1 000 + 250; 12 %: 500 + 60; 6 %: 199,99 + 12 = 2 021,99."""
  return invoice_with(
    [
      item(id="a", line_total=1000, unit_price=1000, vat_rate=25, vat_amount=250),
      item(id="b", line_total=500, unit_price=500, vat_rate=12, vat_amount=60),
      item(id="c", line_total=199.99, unit_price=199.99, vat_rate=6, vat_amount=12),
    ]
  )


def rows(lines: list[dict[str, Any]]) -> list[list[Any]]:
  return [[line["account_number"], to_double(line["debit_amount"]), to_double(line["credit_amount"])] for line in lines]


def ok(result: dict[str, Any]) -> dict[str, Any]:
  if not result["ok"]:
    raise AssertionError(f"refused: {result['reason']}")
  return result


def side_totals(lines: list[dict[str, Any]]) -> tuple[float, float]:
  debit = credit = 0.0
  for line in lines:
    debit = debit + to_double(line["debit_amount"])
    credit = credit + to_double(line["credit_amount"])
  return round_ore_double(debit), round_ore_double(credit)


def _js_json(bag: dict[str, Any] | None) -> str:
  """JSON.stringify of a dimension bag: integer-like keys first in numeric order, as a JS object holds them."""
  bag = bag or {}
  numeric = sorted((k for k in bag if k.isdigit()), key=int)
  ordered = {k: bag[k] for k in [*numeric, *(k for k in bag if not k.isdigit())]}
  return json.dumps(ordered, separators=(",", ":"), ensure_ascii=False)


def net_by_cell(lines: list[dict[str, Any]], settlement: str = "1930") -> dict[str, float]:
  """Net credit per account and dimension bag, settlement leg excluded."""
  cells: dict[str, float] = {}
  for line in lines:
    if line["account_number"] == settlement:
      continue
    key = f"{line['account_number']}|{_js_json(line.get('dimensions'))}"
    cells[key] = round_ore_double(cells.get(key, 0.0) + to_double(line["credit_amount"]) - to_double(line["debit_amount"]))
  return {key: value for key, value in cells.items() if value != 0}


def pay_in_installments(invoice: dict[str, Any], amounts: list[float], settlement: str = "1930") -> list[dict[str, Any]]:
  """Book the invoice in the given installments; returns every entry."""
  paid = 0.0
  entries = []
  for amount in amounts:
    entry = ok(build_invoice_cash_partial_lines(invoice, "aktiebolag", {"priorPaid": paid, "amount": amount}, "Kund AB", settlement))
    paid = entry["paidAfter"]
    entries.append(entry)
  return entries


def whole_payment(invoice: dict[str, Any]) -> list[dict[str, Any]]:
  return build_invoice_cash_lines(invoice, "aktiebolag", None, "1930")["lines"]


def all_lines(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [line for entry in entries for line in entry["lines"]]


def mulberry32(seed: int) -> Callable[[], float]:
  """The TS's deterministic pseudo-random source, in 32-bit integer arithmetic as JS does it."""

  def i32(x: int) -> int:
    x &= 0xFFFFFFFF
    return x - 0x100000000 if x & 0x80000000 else x

  def imul(a: int, b: int) -> int:
    return i32((a & 0xFFFFFFFF) * (b & 0xFFFFFFFF))

  def ushr(x: int, n: int) -> int:
    return (x & 0xFFFFFFFF) >> n

  state = seed

  def random() -> float:
    nonlocal state
    state = i32(state + 0x6D2B79F5)
    t = state
    t = imul(t ^ ushr(t, 15), t | 1)
    t = i32(t ^ i32(t + imul(t ^ ushr(t, 7), t | 61)))
    return ushr(t ^ ushr(t, 14), 0) / 4294967296

  return random


def sign(x: float) -> float:
  return 0.0 if x == 0 else math.copysign(1.0, x)


class TestBuildInvoiceCashPartialLines:
  def test_books_each_installment_pro_rata_and_the_three_add_up_to_the_whole_invoice(self) -> None:
    first, second, last = pay_in_installments(single_rate(), [500, 400, 334.56])

    assert rows(first["lines"]) == [["1930", 500, 0], ["3001", 0, 400], ["2611", 0, 100]]
    assert first["settles"] is False
    assert first["paidAfter"] == 500
    assert first["description"] == "Kontant delbetalning kundfaktura 2026-042, Kund AB"

    assert rows(second["lines"]) == [["1930", 400, 0], ["3001", 0, 320], ["2611", 0, 80]]

    assert rows(last["lines"]) == [["1930", 334.56, 0], ["3001", 0, 267.65], ["2611", 0, 66.91]]
    assert last["settles"] is True
    assert last["paidAfter"] == 1234.56
    assert last["description"] == "Kontant slutbetalning kundfaktura 2026-042, Kund AB"

  def test_reports_what_the_earlier_installments_recognised_per_account(self) -> None:
    _, second, last = pay_in_installments(single_rate(), [500, 400, 334.56])
    assert second["recognisedBefore"] == {"3001": 400, "2611": 100}
    assert last["recognisedBefore"] == {"3001": 720, "2611": 180}

  def test_reports_nothing_recognised_before_the_first_installment(self) -> None:
    [first] = pay_in_installments(single_rate(), [500])
    assert first["recognisedBefore"] == {"3001": 0, "2611": 0}

  def test_splits_mixed_rates_per_rate_and_lands_every_rate_on_its_full_amount(self) -> None:
    invoice = mixed_rates()
    entries = pay_in_installments(invoice, [700, 0.01, 1000, 321.98])

    for entry in entries:
      debit, credit = side_totals(entry["lines"])
      assert debit == credit
    booked = net_by_cell(all_lines(entries))
    assert booked == net_by_cell(whole_payment(invoice))
    assert booked == {"3001|{}": 1000, "2611|{}": 250, "3002|{}": 500, "2621|{}": 60, "3003|{}": 199.99, "2631|{}": 12}

  def test_keeps_every_moms_line_of_an_installment_within_one_ore_of_its_exact_share(self) -> None:
    invoice = mixed_rates()
    rates = {"2611": 250, "2621": 60, "2631": 12}
    amounts = [700, 0.01, 1000, 321.98]
    entries = pay_in_installments(invoice, amounts)
    for i, entry in enumerate(entries):
      for line in (line for line in entry["lines"] if line["account_number"] in rates):
        exact = (rates[line["account_number"]] * amounts[i]) / invoice["total"]
        assert abs(to_double(line["credit_amount"]) - to_double(line["debit_amount"]) - exact) <= 0.01 + 1e-9

  def test_books_one_payment_of_the_whole_invoice_exactly_like_the_whole_payment_entry(self) -> None:
    invoice = mixed_rates()
    whole = ok(build_invoice_cash_partial_lines(invoice, "aktiebolag", {"priorPaid": 0, "amount": invoice["total"]}, None, "1930"))
    assert rows(whole["lines"]) == rows(whole_payment(invoice))

  def test_debits_the_settlement_account_the_caller_names(self) -> None:
    [first] = pay_in_installments(single_rate(), [500], "1689")
    line = first["lines"][0]
    assert (line["account_number"], to_double(line["debit_amount"]), to_double(line["credit_amount"])) == ("1689", 500, 0)

  def test_splits_a_negative_row_rabatt_on_its_own_account_on_the_debit_side_and_nets_it_out(self) -> None:
    invoice = invoice_with(
      [
        item(id="a", line_total=1000, unit_price=1000, vat_rate=25, vat_amount=250),
        item(id="b", line_total=-100, unit_price=-100, vat_rate=25, vat_amount=-25, revenue_account="3731"),
      ]
    )
    assert invoice["total"] == 1125

    entries = pay_in_installments(invoice, [450, 675])
    assert rows(entries[0]["lines"]) == [["1930", 450, 0], ["3001", 0, 400], ["3731", 40, 0], ["2611", 0, 90]]
    assert net_by_cell(all_lines(entries)) == net_by_cell(whole_payment(invoice))

  def test_carries_each_revenue_bucket_its_dimension_bag_and_the_settlement_leg_the_invoice_bag(self) -> None:
    invoice = invoice_with(
      [
        item(id="a", line_total=600, unit_price=600, vat_rate=25, vat_amount=150, dimensions={"6": "P1"}),
        item(id="b", line_total=400, unit_price=400, vat_rate=25, vat_amount=100, dimensions={"6": "P2"}),
      ],
      default_dimensions={"1": "K10"},
    )
    entries = pay_in_installments(invoice, [500, 750])
    assert [
      [line["account_number"], to_double(line["credit_amount"]) + to_double(line["debit_amount"]), line["dimensions"]] for line in entries[0]["lines"]
    ] == [
      ["1930", 500, {"1": "K10"}],
      ["3001", 240, {"1": "K10", "6": "P1"}],
      ["3001", 160, {"1": "K10", "6": "P2"}],
      ["2611", 100, {"1": "K10"}],
    ]
    assert net_by_cell(all_lines(entries)) == net_by_cell(whole_payment(invoice))

  def test_splits_an_invoice_without_loaded_items_from_its_header_amounts(self) -> None:
    invoice = invoice_with([], subtotal=800, vat_amount=200, total=1000, items=[])
    entries = pay_in_installments(invoice, [333.33, 666.67])
    assert rows(entries[0]["lines"]) == [["1930", 333.33, 0], ["3001", 0, 266.66], ["2611", 0, 66.67]]
    assert net_by_cell(all_lines(entries)) == {"3001|{}": 800, "2611|{}": 200}

  def test_splits_a_reverse_charge_invoice_on_its_revenue_account_alone(self) -> None:
    invoice = invoice_with([item(line_total=2000, unit_price=2000, vat_rate=0, vat_amount=0)], vat_treatment="reverse_charge")
    [first] = pay_in_installments(invoice, [500])
    assert rows(first["lines"]) == [["1930", 500, 0], ["3308", 0, 500]]

  def test_telescopes_for_any_split_every_entry_balances_and_the_sum_is_the_whole_invoice(self) -> None:
    # Deterministic pseudo-random invoices and splits (mulberry32).
    random = mulberry32(20261003)
    rates = [25, 12, 6, 0]
    for _run in range(200):
      items = []
      for i in range(1 + math.floor(random() * 4)):
        net = round_ore_double(1 + random() * 20000)
        rate = rates[math.floor(random() * len(rates))]
        items.append(
          item(
            id=f"i{i}",
            line_total=net,
            unit_price=net,
            vat_rate=rate,
            vat_amount=round_ore_double((net * rate) / 100),
            dimensions={"6": f"P{i}"} if random() < 0.3 else None,
          )
        )
      invoice = invoice_with(items)
      amounts: list[float] = []
      left = invoice["total"]
      while left > 0:
        amount = left if random() < 0.25 else min(left, round_ore_double(0.01 + random() * invoice["total"] * 0.6))
        amounts.append(amount)
        left = round_ore_double(left - amount)

      entries = pay_in_installments(invoice, amounts)
      whole = net_by_cell(whole_payment(invoice))
      for i, entry in enumerate(entries):
        debit, credit = side_totals(entry["lines"])
        assert debit == credit
        assert to_double(entry["lines"][0]["debit_amount"]) == amounts[i]
        for line in entry["lines"]:
          assert to_double(line["debit_amount"]) >= 0
          assert to_double(line["credit_amount"]) >= 0
        # From one krona up, no installment puts a line on the other side of the whole-payment entry (only the
        # residual line could, and only on a payment of a few öre).
        if amounts[i] >= 1:
          for cell, net in net_by_cell(entry["lines"]).items():
            assert cell in whole and sign(net) == sign(whole[cell])
      assert entries[-1]["settles"] is True
      assert net_by_cell(all_lines(entries)) == whole

  def test_leaves_nothing_for_a_later_credit_note_to_over_or_under_reverse(self) -> None:
    # A credit note can follow a paid invoice (creditNoteNeedsJournalEntry), never a part-paid one; it reverses the
    # whole invoice, which the installments must therefore have recognised exactly.
    invoice = mixed_rates()
    entries = pay_in_installments(invoice, [1000, 500, 521.99])
    credit_note = {
      **invoice,
      "id": "cn-1",
      "invoice_number": "KR-2026-042",
      "total": -invoice["total"],
      "subtotal": -invoice["subtotal"],
      "vat_amount": -invoice["vat_amount"],
      "items": [{**build_credit_note_item("cn-1", i), "id": f"cn-{i['id']}", "created_at": i["created_at"]} for i in invoice["items"] or []],
    }
    reversal = build_credit_note_lines(credit_note, "aktiebolag")
    net = net_by_cell([*all_lines(entries), *reversal], "1510")
    net.pop("1930|{}", None)
    assert net == {}


class TestRefusals:
  def test_refuses_a_foreign_currency_invoice(self) -> None:
    result = build_invoice_cash_partial_lines(
      invoice_with([item()], currency="EUR", exchange_rate=11.5), "aktiebolag", {"priorPaid": 0, "amount": 100}, None, "1930"
    )
    assert result == {"ok": False, "reason": "foreign_currency"}

  def test_refuses_an_invoice_with_a_rot_rut_deduction_on_the_header(self) -> None:
    result = build_invoice_cash_partial_lines(invoice_with([item()], deduction_total=300), "aktiebolag", {"priorPaid": 0, "amount": 100}, None, "1930")
    assert result == {"ok": False, "reason": "tax_deduction"}

  def test_refuses_an_invoice_with_a_deduction_on_an_item(self) -> None:
    result = build_invoice_cash_partial_lines(invoice_with([item(deduction_type="rot")]), "aktiebolag", {"priorPaid": 0, "amount": 100}, None, "1930")
    assert result == {"ok": False, "reason": "tax_deduction"}

  def test_refuses_an_invoice_whose_lines_do_not_add_up_to_its_total(self) -> None:
    result = build_invoice_cash_partial_lines(invoice_with([item()], total=1300), "aktiebolag", {"priorPaid": 0, "amount": 100}, None, "1930")
    assert result == {"ok": False, "reason": "lines_do_not_match_total"}

  @pytest.mark.parametrize(
    ("prior_paid", "amount"),
    [
      pytest.param(0, 0, id="a zero payment"),
      pytest.param(0, -10, id="a negative payment"),
      pytest.param(1000, 234.57, id="more than what is owed"),
      pytest.param(1234.56, 1, id="an invoice already paid in full"),
      pytest.param(-1, 100, id="a negative prior payment"),
    ],
  )
  def test_refuses(self, prior_paid: float, amount: float) -> None:
    result = build_invoice_cash_partial_lines(single_rate(), "aktiebolag", {"priorPaid": prior_paid, "amount": amount}, None, "1930")
    assert result == {"ok": False, "reason": "invalid_amount"}
