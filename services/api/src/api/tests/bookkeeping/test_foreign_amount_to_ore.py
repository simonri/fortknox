"""Port of src/lib/bookkeeping/__tests__/foreign-amount-to-ore.test.ts (10 cases, 130 runs).

A foreign amount times a rate rounds one way at every door: on the written decimals, as Postgres numeric rounds it.
The pairs are real production amounts and rates, every one an exact half öre or a product the double lands on the
wrong side of; `sek` is what SELECT round(a * b, 2) answers.

The doors are other chunks' ports. The accrual hint is a web component (resolveAccrualAmountSek): its case is
apps/web/src/components/bookkeeping/accrual-k2-hint-foreign-ore.test.ts. underlagTotalSek (documents.api.06) and
invoiceTotalSek (purchasing.api.09) are not ported yet, and sekBookedSettlement (invoicing.delta.18) is a PortStub:
their cases are needs_stub. The single-match and batch doors whose old-pin port still rounds on the double are strict
xfails behind the delta chunk that brings them to f55bc8614.
"""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.invoice_payment_lines import build_invoice_payment_clearing_lines
from api.currency.currency_utils import resolve_sek_amount, resolve_sek_amount_or_null, sek_of_foreign
from api.currency.supplier_invoice_rate import supplier_invoice_sek_amounts
from api.invoices.apply_supplier_payment import plan_supplier_bank_match
from api.invoices.batch_allocation_preview import build_batch_allocation_preview
from api.money import js_math_round, multiply_ore
from api.tests.port_manifest import behind_pin

UNDERLAG_TOTAL_SEK = "api.documents.underlag_bank_candidates.underlag_total_sek"
INVOICE_TOTAL_SEK = "api.supplier_invoices.attest_policy.invoice_total_sek"
SEK_BOOKED_SETTLEMENT = "api.invoices.sek_booked_settlement.sek_booked_settlement"
PAYMENT_LINES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-payment-lines.ts", "1510 cleared at sekOfForeign of the remaining")
SUPPLIER_PAYMENT_HEAD = behind_pin("files", "src/lib/invoices/apply-supplier-payment.ts", "2440 cleared at sekOfForeign of the remaining")
BATCH_PREVIEW_HEAD = behind_pin("files", "src/lib/invoices/batch-allocation-preview.ts", "an optional row currency, 1510 at sekOfForeign")
# The pairs the old-pin single-match doors round on the double to the other side of the half öre.
ON_THE_DOUBLE = frozenset({0, 1, 2, 3, 4, 6, 12})

PAIRS: list[tuple[float, float, float]] = [
  (1630, 11.1465, 18168.8),
  (1410, 11.1465, 15716.57),
  (850, 10.9155, 9278.18),
  (835, 11.055, 9230.93),
  (50, 10.9635, 548.18),
  (150, 11.7285, 1759.28),
  (30, 10.9455, 328.37),
  (595, 10.973, 6528.94),
  (1450, 11.0565, 16031.93),
  (3419, 10.885, 37215.82),
  (4450, 11.7829, 52433.91),
  (56650, 11.1465, 631449.23),
  (33.33, 11.5, 383.3),
]


def pairs(behind: pytest.MarkDecorator | None = None, failing: frozenset[int] = frozenset()) -> list[Any]:
  """The pairs, those at the indexes in `failing` marked `behind` (the old-pin port rounds them on the double)."""
  return [pytest.param(*pair, id=f"{pair[0]}x{pair[1]}", marks=behind if behind and i in failing else ()) for i, pair in enumerate(PAIRS)]


def ore(value: Any) -> Decimal | None:
  """A JS number compared by value: the decimals it prints as."""
  return None if value is None else Decimal(str(value))


def whole(sek: float) -> float:
  return js_math_round(sek)


# What round(amount * rate, 2) answers on numeric: the definition is held to it by
# tests/pg/fx-settlement-doors.pg.test.ts.
def rpc_answer(amount: float, rate: float) -> Decimal:
  return multiply_ore(amount, rate)


class TestAForeignAmountInOre:
  @pytest.mark.parametrize(("amount", "rate", "sek"), pairs())
  def test_is_the_rpc_answer(self, amount: float, rate: float, sek: float) -> None:
    assert ore(rpc_answer(amount, rate)) == ore(sek)
    assert ore(sek_of_foreign(amount, rate)) == ore(sek)

  @pytest.mark.parametrize(("amount", "rate", "sek"), pairs())
  def test_on_the_conversion_ladder(self, amount: float, rate: float, sek: float) -> None:
    assert ore(resolve_sek_amount_or_null(amount, None, "EUR", rate)) == ore(sek)
    assert ore(resolve_sek_amount(amount, None, "EUR", rate)) == ore(sek)

  @pytest.mark.parametrize(("amount", "rate", "sek"), pairs())
  def test_on_the_sek_twins_of_a_supplier_invoice(self, amount: float, rate: float, sek: float) -> None:
    twins = supplier_invoice_sek_amounts({"rate": rate, "date": None, "source": "manual"}, subtotal=amount, vat_amount=0, total=amount)  # type: ignore[typeddict-item]
    assert ore(twins["total_sek"]) == ore(sek)

  @pytest.mark.needs_stub(UNDERLAG_TOTAL_SEK)
  @pytest.mark.parametrize(("amount", "rate", "sek"), pairs())
  def test_on_the_underlag_beside_the_bank_rows(self, amount: float, rate: float, sek: float) -> None:
    from api.documents.underlag_bank_candidates import underlag_total_sek

    assert ore(underlag_total_sek({"total": amount, "currency": "EUR"}, rate)) == ore(sek)

  @pytest.mark.needs_stub(INVOICE_TOTAL_SEK)
  @pytest.mark.parametrize(("amount", "rate", "sek"), pairs())
  def test_on_the_attest_limits(self, amount: float, rate: float, sek: float) -> None:
    from api.supplier_invoices.attest_policy import invoice_total_sek

    assert ore(invoice_total_sek({"currency": "EUR", "total": amount, "total_sek": None, "exchange_rate": rate})) == ore(sek)

  @pytest.mark.parametrize(("amount", "rate", "sek"), pairs(PAYMENT_LINES_HEAD, ON_THE_DOUBLE))
  def test_clears_1510_at_the_rpc_answer_on_the_customer_single_match(self, amount: float, rate: float, sek: float) -> None:
    result = build_invoice_payment_clearing_lines(
      {"amount": whole(sek), "amount_sek": None, "currency": "SEK", "exchange_rate": None},
      {"currency": "EUR", "exchange_rate": rate, "remaining_amount": amount, "total": amount, "paid_amount": 0},
      "x",
      amount,
      "1930",
    )
    assert ore(result["arSek"]) == ore(sek)

  @pytest.mark.parametrize(("amount", "rate", "sek"), pairs(SUPPLIER_PAYMENT_HEAD, ON_THE_DOUBLE))
  def test_clears_2440_at_the_rpc_answer_on_the_supplier_single_match(self, amount: float, rate: float, sek: float) -> None:
    planned = plan_supplier_bank_match(
      {
        "invoice": {
          "total": amount,
          "paid_amount": 0,
          "remaining_amount": amount,
          "currency": "EUR",
          "exchange_rate": rate,
          "registration_journal_entry_id": "je",
        },
        "transaction": {"amount": -whole(sek), "currency": "SEK", "amount_sek": None},
        "accountingMethod": "accrual",
      }
    )
    assert planned["ok"]
    booking = planned["plan"]["booking"]
    assert booking["kind"] == "clearing"
    assert ore(booking["paymentAmount"]) == ore(sek)

  @pytest.mark.parametrize(("amount", "rate", "sek"), pairs(BATCH_PREVIEW_HEAD, frozenset(range(len(PAIRS)))))
  def test_in_the_batch_preview(self, amount: float, rate: float, sek: float) -> None:
    preview = build_batch_allocation_preview(
      {
        "transaction": {"amount": whole(sek), "date": "2026-06-05"},
        "bankAccount": "1930",
        "allocations": [{"kind": "customer_invoice", "invoice_id": "a", "amount": whole(sek)}],
        "invoices": {"a": {"currency": "EUR", "exchange_rate": rate, "remaining_amount": amount, "total": amount}},
      }
    )
    line = next((line for line in preview["lines"] if line["account_number"] == "1510"), None)
    assert line is not None
    assert ore(line["credit"]) == ore(sek)

  @pytest.mark.needs_stub(SEK_BOOKED_SETTLEMENT)
  @pytest.mark.parametrize(("amount", "rate", "sek"), pairs())
  def test_in_the_link_gate(self, amount: float, rate: float, sek: float) -> None:
    from api.invoices.sek_booked_settlement import sek_booked_settlement

    gate = sek_booked_settlement([{"currency": "SEK", "amount_in_currency": None, "sideSek": sek}], "EUR", rate, amount)
    assert gate["eligible"] is True
    assert ore(gate["bookedSek"]) == ore(sek)
