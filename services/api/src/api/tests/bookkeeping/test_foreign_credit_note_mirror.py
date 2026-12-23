"""Port of src/lib/bookkeeping/__tests__/foreign-credit-note-mirror.test.ts (2 cases, 12 runs).

A full credit note of a foreign invoice cancels it to the öre on every account. Its rows are the original's negated,
so minus an amount must convert to minus its SEK. roundOre takes a negative exact half toward zero (a pinned product
decision about credit notes in kronor), which at a foreign rate put the credit one öre beside the invoice: 56650 EUR
at 11.1465, a production row, left 0.01 on 1510 and on revenue.

Both hold already on the old-pin invoice-lines.ts and currency-utils.ts ports (sek_of_foreign rounds on the decimals).
"""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.invoice_lines import build_credit_note_lines, build_invoice_registration_lines
from api.currency.currency_utils import resolve_sek_amount_or_null, sek_of_foreign
from api.money import round_ore

PAIRS: list[tuple[float, float]] = [
  (56650, 11.1465),
  (3419, 10.885),
  (150, 11.7285),
  (595, 10.973),
  (4450, 11.7829),
  (1450, 11.0565),
]


def pairs() -> list[Any]:
  return [pytest.param(*pair, id=f"{pair[0]}x{pair[1]}") for pair in PAIRS]


def item(amount: float) -> dict[str, Any]:
  return {
    "id": "i",
    "invoice_id": "x",
    "description": "d",
    "quantity": 1,
    "unit": "st",
    "unit_price": amount,
    "line_total": amount,
    "vat_rate": 0,
    "vat_amount": 0,
    "sort_order": 0,
  }


def document(id_: str, amount: float, rate: float) -> dict[str, Any]:
  return {
    "id": id_,
    "invoice_number": id_,
    "currency": "EUR",
    "exchange_rate": rate,
    "vat_treatment": "export",
    "delivery_country": None,
    "default_dimensions": None,
    "vat_amount": 0,
    "vat_amount_sek": 0,
    "subtotal": amount,
    "total": amount,
    "subtotal_sek": sek_of_foreign(amount, rate),
    "total_sek": sek_of_foreign(amount, rate),
    "items": [item(amount)],
  }


def net(lines: list[dict[str, Any]]) -> dict[str, Decimal]:
  by_account: dict[str, Decimal] = {}
  for line in lines:
    by_account[line["account_number"]] = round_ore(
      by_account.get(line["account_number"], Decimal(0)) + Decimal(str(line["debit_amount"])) - Decimal(str(line["credit_amount"]))
    )
  return by_account


class TestAFullCreditNoteOfAForeignInvoice:
  @pytest.mark.parametrize(("amount", "rate"), pairs())
  def test_nets_to_zero_on_every_account(self, amount: float, rate: float) -> None:
    invoice = build_invoice_registration_lines(document("F1", amount, rate), "aktiebolag")
    credit = build_credit_note_lines(document("K1", -amount, rate), "aktiebolag")
    nets = net([*invoice, *credit])
    assert nets
    for account, balance in nets.items():
      assert (account, balance) == (account, 0)

  @pytest.mark.parametrize(("amount", "rate"), pairs())
  def test_converts_minus_the_amount_to_minus_its_sek_at_every_step(self, amount: float, rate: float) -> None:
    plus = resolve_sek_amount_or_null(amount, None, "EUR", rate)
    assert plus is not None
    assert Decimal(str(resolve_sek_amount_or_null(-amount, None, "EUR", rate))) == -Decimal(str(plus))
    assert Decimal(str(sek_of_foreign(-amount, rate))) == -Decimal(str(sek_of_foreign(amount, rate)))
