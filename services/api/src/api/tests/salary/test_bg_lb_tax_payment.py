"""Port of src/lib/salary/payment/__tests__/bg-lb-tax-payment.test.ts (12 cases): the single-payment LB file to a
bankgiro receiver (skatt + arbetsgivaravgifter to Skatteverket with the Skattekontot OCR)."""

from typing import Any

import pytest
from api.salary.payment.bg_lb_generator import generate_bankgiro_payment_bg_lb

COMPANY: Any = {"name": "Acme AB", "senderBankgiro": "123-4567"}
OPTIONS: Any = {"paymentDate": "2026-05-12", "periodLabel": "2026-04"}


def generate(amount: float = 1000, **payment: Any) -> dict[str, Any]:
  return generate_bankgiro_payment_bg_lb(COMPANY, {"receiverBankgiro": "5050-1055", "ocr": "55601234566", "amount": amount, **payment}, OPTIONS)


def records(result: dict[str, Any]) -> list[str]:
  return [line for line in result["content"].split("\r\n") if line]


class TestGenerateBankgiroPaymentBgLb:
  def test_produces_opening_tk14_and_closing_records(self) -> None:
    result = generate(12345.67, receiverName="Skatteverket")
    rows = records(result)
    assert len(rows) == 3
    assert [r[:2] for r in rows] == ["11", "14", "29"]
    assert result["recordCount"] == 1
    assert result["totalAmount"] == 12345.67

  def test_all_records_are_exactly_80_characters(self) -> None:
    for line in records(generate()):
      assert len(line) == 80

  def test_encodes_receiver_bankgiro_right_justified_zero_padded(self) -> None:
    assert generate()["content"].split("\r\n")[1][2:12] == "0050501055"

  def test_writes_the_ocr_left_justified_and_blank_filled_so_the_bank_reads_its_exact_digits(self) -> None:
    # The supplier payment file's field style: a zero-filled OCR reads as another number and the bank refuses the file
    # (crm#1952).
    assert generate()["content"].split("\r\n")[1][12:37] == "55601234566" + " " * 14

  def test_keeps_an_ocr_of_the_full_25_digits_intact(self) -> None:
    ocr = "1234567890123456789012345"
    assert generate(ocr=ocr)["content"].split("\r\n")[1][12:37] == ocr

  def test_encodes_amount_in_ore(self) -> None:
    assert generate(12345.67)["content"].split("\r\n")[1][37:49] == "000001234567"

  def test_rejects_invalid_receiver_bankgiro(self) -> None:
    with pytest.raises(ValueError, match="mottagar-bankgiro"):
      generate(100, receiverBankgiro="invalid")

  def test_rejects_invalid_ocr(self) -> None:
    with pytest.raises(ValueError, match="OCR"):
      generate(100, ocr="abcdef")

  def test_opening_record_per_the_lb_manual(self) -> None:
    opening = generate()["content"].split("\r\n")[0]
    assert opening[2:12] == "0001234567"
    assert opening[18:40] == "LEVERANTÖRSBETALNINGAR"
    assert opening[40:46] == "260512"
    assert opening[46:59] == " " * 13
    assert opening[59:62] == "SEK"
    assert opening[62:80] == " " * 18

  def test_payment_record_date_blank_and_receiver_name_as_sender_information(self) -> None:
    payment = generate(receiverName="Skatteverket")["content"].split("\r\n")[1]
    assert payment[49:55] == "260512"
    assert payment[55:60] == " " * 5
    assert payment[60:80] == "Skatteverket".ljust(20)

  def test_closing_record_counts_payment_records_only(self) -> None:
    closing = records(generate(100.5))[2]
    assert closing[2:12] == "0001234567"
    assert closing[12:20] == "00000001"
    assert closing[32:33] == " "

  def test_closing_record_sums_total_amount_in_ore(self) -> None:
    assert records(generate(100.5))[2][20:32] == "000000010050"
