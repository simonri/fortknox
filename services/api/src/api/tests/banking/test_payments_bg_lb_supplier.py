"""Port of src/lib/payments/__tests__/bg-lb-supplier.test.ts (6 cases): generateSupplierBgLb (api.transactions.payments.bg_lb)."""

from typing import Any

import pytest
from api.transactions.payments.bg_lb import generate_supplier_bg_lb

PAYMENTS: list[dict[str, Any]] = [
  {
    "payee": {"type": "bankgiro", "bankgiro": "5050-1055"},
    "reference": "55601234566",
    "amount": 980,
    "payment_date": "2026-11-02",
    "payee_name": "Derome Bygg & Industri AB",
  },
  {
    "payee": {"type": "plusgiro", "plusgiro": "123456-6"},
    "reference": "F-2026-118",
    "amount": 12345.67,
    "payment_date": "2026-11-05",
    "payee_name": "Åkeri Öst",
  },
]


def generate(sender: str = "991-2346", payments: list[dict[str, Any]] | None = None) -> str:
  return generate_supplier_bg_lb(sender, PAYMENTS if payments is None else payments, write_date="2026-10-25")


def records() -> list[str]:
  return [line for line in generate().split("\r\n") if line]


class TestGenerateSupplierBgLb:
  def test_writes_tk11_the_payments_and_tk29_every_record_80_characters_and_crlf(self) -> None:
    assert generate().endswith("\r\n")
    assert [line[:2] for line in records()] == ["11", "14", "54", "29"]
    assert {len(line) for line in records()} == {80}

  def test_opens_with_the_sender_the_write_date_and_no_section_date(self) -> None:
    opening = records()[0]
    assert opening[2:12] == "0009912346"
    assert opening[12:18] == "261025"
    assert opening[18:40] == "LEVERANTÖRSBETALNINGAR"
    assert opening[40:46] == " " * 6
    assert opening[59:62] == "SEK"

  def test_puts_receiver_reference_amount_and_date_in_each_payment_record(self) -> None:
    _, bankgiro, plusgiro, _ = records()
    assert bankgiro[2:12] == "0050501055"
    assert bankgiro[12:37] == "55601234566".ljust(25)
    assert bankgiro[37:49] == "000000098000"
    assert bankgiro[49:55] == "261102"
    assert bankgiro[55:60] == " " * 5
    assert bankgiro[60:80] == "Derome Bygg & Indust"

    assert plusgiro[2:12] == "0001234566"
    assert plusgiro[12:37] == "F-2026-118".ljust(25)
    assert plusgiro[37:49] == "000001234567"
    assert plusgiro[49:55] == "261105"
    assert plusgiro[60:80] == "Åkeri Öst".ljust(20)

  def test_closes_with_the_payment_count_and_total_in_ore(self) -> None:
    closing = records()[-1]
    assert closing[2:12] == "0009912346"
    assert closing[12:20] == "00000002"
    assert closing[20:32] == "000001332567"
    assert closing[32:33] == " "

  def test_reads_no_clock(self) -> None:
    assert generate() == generate()

  def test_refuses_an_invalid_sender_an_empty_section_and_an_amount_not_above_zero(self) -> None:
    with pytest.raises(ValueError, match="Ogiltigt avsändar-bankgiro"):
      generate("12")
    with pytest.raises(ValueError, match="minst en betalning"):
      generate(payments=[])
    with pytest.raises(ValueError, match="större än noll"):
      generate(payments=[{**PAYMENTS[0], "amount": 0}])
