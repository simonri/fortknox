"""lib/bookkeeping/__tests__/rot-rut-entries.test.ts: öre rounding on the rot/rut payout voucher (subject ported early by
bookkeeping.api.06), with the engine's findFiscalPeriod / createJournalEntry replaced as the TS mocked them."""

from typing import Any

import pytest
from api.bookkeeping.rot_rut_entries import create_rot_rut_payout_entry, create_rot_rut_payout_set_entry
from api.money import js_math_round, to_double
from api.tests.bookkeeping.invoice_fakes import Captured

pytestmark = pytest.mark.asyncio

BASE: dict[str, Any] = {"requestId": "req-1", "requestName": "ROT 2026-07", "deductionType": "rot", "paymentDate": "2026-07-10"}


def booked_lines(captured: Captured) -> list[dict[str, Any]]:
  return [{"account": line["account_number"], "debit": line["debit_amount"], "credit": line["credit_amount"]} for line in captured.input["lines"]]


def assert_balanced(captured: Captured) -> None:
  debit = credit = 0.0
  for line in booked_lines(captured):
    debit += to_double(line["debit"])
    credit += to_double(line["credit"])
  assert js_math_round(debit * 100) / 100 == js_math_round(credit * 100) / 100


async def test_credits_1513_with_the_full_receivable_and_debits_3740_the_remainder(captured: Captured) -> None:
  await create_rot_rut_payout_entry(None, "company-1", "user-1", {**BASE, "amount": 671, "oreRounding": 0.25})  # type: ignore[arg-type]
  assert booked_lines(captured) == [
    {"account": "1930", "debit": 671, "credit": 0},
    {"account": "3740", "debit": 0.25, "credit": 0},
    {"account": "1513", "debit": 0, "credit": 671.25},
  ]
  assert_balanced(captured)


async def test_books_no_3740_line_for_a_whole_kronor_receivable(captured: Captured) -> None:
  await create_rot_rut_payout_entry(None, "company-1", "user-1", {**BASE, "amount": 3000, "oreRounding": 0})  # type: ignore[arg-type]
  assert booked_lines(captured) == [{"account": "1930", "debit": 3000, "credit": 0}, {"account": "1513", "debit": 0, "credit": 3000}]


async def test_keeps_the_voucher_unchanged_when_no_rounding_is_passed(captured: Captured) -> None:
  await create_rot_rut_payout_entry(None, "company-1", "user-1", {**BASE, "amount": 3000})  # type: ignore[arg-type]
  assert [line["account"] for line in booked_lines(captured)] == ["1930", "1513"]


async def test_allows_a_krona_or_more_across_several_invoices(captured: Captured) -> None:
  await create_rot_rut_payout_entry(None, "company-1", "user-1", {**BASE, "amount": 1871, "oreRounding": 1.25, "invoiceCount": 2})  # type: ignore[arg-type]
  assert booked_lines(captured) == [
    {"account": "1930", "debit": 1871, "credit": 0},
    {"account": "3740", "debit": 1.25, "credit": 0},
    {"account": "1513", "debit": 0, "credit": 1872.25},
  ]
  assert_balanced(captured)


async def test_refuses_a_krona_or_more_per_invoice(captured: Captured) -> None:
  with pytest.raises(ValueError, match="Invalid öre rounding"):
    await create_rot_rut_payout_entry(None, "company-1", "user-1", {**BASE, "amount": 1871, "oreRounding": 2, "invoiceCount": 2})  # type: ignore[arg-type]


async def test_refuses_a_remainder_of_a_krona_or_more(captured: Captured) -> None:
  with pytest.raises(ValueError, match="Invalid öre rounding"):
    await create_rot_rut_payout_entry(None, "company-1", "user-1", {**BASE, "amount": 671, "oreRounding": 1})  # type: ignore[arg-type]
  with pytest.raises(ValueError, match="Invalid öre rounding"):
    await create_rot_rut_payout_entry(None, "company-1", "user-1", {**BASE, "amount": 671, "oreRounding": -0.1})  # type: ignore[arg-type]
  assert captured.inputs == []


async def test_set_entry_rounds_per_leg_and_keeps_the_bank_leg_at_the_transfer(captured: Captured) -> None:
  await create_rot_rut_payout_set_entry(
    None,  # type: ignore[arg-type]
    "company-1",
    "user-1",
    {
      "paymentDate": "2026-07-10",
      "legs": [
        {"requestId": "req-1", "requestName": "ROT A", "deductionType": "rot", "amount": 2500, "oreRounding": 0},
        {"requestId": "req-2", "requestName": "RUT B", "deductionType": "rut", "amount": 2250, "oreRounding": 0.75},
      ],
    },
  )
  assert booked_lines(captured) == [
    {"account": "1930", "debit": 4750, "credit": 0},
    {"account": "3740", "debit": 0.75, "credit": 0},
    {"account": "1513", "debit": 0, "credit": 2500},
    {"account": "1513", "debit": 0, "credit": 2250.75},
  ]
  assert_balanced(captured)
