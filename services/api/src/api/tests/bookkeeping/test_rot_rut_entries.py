"""lib/bookkeeping/__tests__/rot-rut-entries.test.ts: öre rounding on the rot/rut payout voucher (subject ported early by
bookkeeping.api.06), with the engine's findFiscalPeriod / createJournalEntry replaced as the TS mocked them.

A payout that names no account books on the company's primary bank account at f55bc8614, so those cases run for a real
company with no cash accounts (the 1930 fallback). That read and a leg's `recognition` are rot-rut-entries.ts at
f55bc8614 (bookkeeping.delta.22): strict xfails until it lands.
"""

from decimal import Decimal as D
from typing import Any

import pytest
import pytest_asyncio
from api.bookkeeping.rot_rut_entries import create_rot_rut_payout_entry, create_rot_rut_payout_set_entry
from api.money import js_math_round, to_double
from api.tests.bookkeeping.invoice_fakes import Captured
from api.tests.fixtures.pg import Seeded, insert_cash_account, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

HEAD = behind_pin("files", "src/lib/bookkeeping/rot-rut-entries.ts", "a payout naming no account books on the primary; a leg's revenue recognition")

BASE: dict[str, Any] = {"requestId": "req-1", "requestName": "ROT 2026-07", "deductionType": "rot", "paymentDate": "2026-07-10"}


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> Seeded:
  return await seed_company(session)


def booked_lines(captured: Captured) -> list[dict[str, Any]]:
  return [{"account": line["account_number"], "debit": line["debit_amount"], "credit": line["credit_amount"]} for line in captured.input["lines"]]


def assert_balanced(captured: Captured) -> None:
  debit = credit = 0.0
  for line in booked_lines(captured):
    debit += to_double(line["debit"])
    credit += to_double(line["credit"])
  assert js_math_round(debit * 100) / 100 == js_math_round(credit * 100) / 100


async def test_credits_1513_with_the_full_receivable_and_debits_3740_the_remainder(captured: Captured, session: AsyncSession, seeded: Seeded) -> None:
  await create_rot_rut_payout_entry(session, seeded.company_id, seeded.user_id, {**BASE, "amount": 671, "oreRounding": 0.25})
  assert booked_lines(captured) == [
    {"account": "1930", "debit": 671, "credit": 0},
    {"account": "3740", "debit": 0.25, "credit": 0},
    {"account": "1513", "debit": 0, "credit": 671.25},
  ]
  assert_balanced(captured)


async def test_books_no_3740_line_for_a_whole_kronor_receivable(captured: Captured, session: AsyncSession, seeded: Seeded) -> None:
  await create_rot_rut_payout_entry(session, seeded.company_id, seeded.user_id, {**BASE, "amount": 3000, "oreRounding": 0})
  assert booked_lines(captured) == [{"account": "1930", "debit": 3000, "credit": 0}, {"account": "1513", "debit": 0, "credit": 3000}]


async def test_keeps_the_voucher_unchanged_when_no_rounding_is_passed(captured: Captured, session: AsyncSession, seeded: Seeded) -> None:
  await create_rot_rut_payout_entry(session, seeded.company_id, seeded.user_id, {**BASE, "amount": 3000})
  assert [line["account"] for line in booked_lines(captured)] == ["1930", "1513"]


async def test_allows_a_krona_or_more_across_several_invoices(captured: Captured, session: AsyncSession, seeded: Seeded) -> None:
  await create_rot_rut_payout_entry(session, seeded.company_id, seeded.user_id, {**BASE, "amount": 1871, "oreRounding": 1.25, "invoiceCount": 2})
  assert booked_lines(captured) == [
    {"account": "1930", "debit": 1871, "credit": 0},
    {"account": "3740", "debit": 1.25, "credit": 0},
    {"account": "1513", "debit": 0, "credit": 1872.25},
  ]
  assert_balanced(captured)


async def test_refuses_a_krona_or_more_per_invoice(captured: Captured, session: AsyncSession, seeded: Seeded) -> None:
  with pytest.raises(ValueError, match="Invalid öre rounding"):
    await create_rot_rut_payout_entry(session, seeded.company_id, seeded.user_id, {**BASE, "amount": 1871, "oreRounding": 2, "invoiceCount": 2})


async def test_refuses_a_remainder_of_a_krona_or_more(captured: Captured, session: AsyncSession, seeded: Seeded) -> None:
  with pytest.raises(ValueError, match="Invalid öre rounding"):
    await create_rot_rut_payout_entry(session, seeded.company_id, seeded.user_id, {**BASE, "amount": 671, "oreRounding": 1})
  with pytest.raises(ValueError, match="Invalid öre rounding"):
    await create_rot_rut_payout_entry(session, seeded.company_id, seeded.user_id, {**BASE, "amount": 671, "oreRounding": -0.1})
  assert captured.inputs == []


async def test_set_entry_rounds_per_leg_and_keeps_the_bank_leg_at_the_transfer(captured: Captured, session: AsyncSession, seeded: Seeded) -> None:
  await create_rot_rut_payout_set_entry(
    session,
    seeded.company_id,
    seeded.user_id,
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


# the account a payout lands on

LEGS = [{"requestId": "req-1", "requestName": "ROT A", "deductionType": "rot", "amount": 2500}]


@HEAD
async def test_books_on_the_primary_bank_account_when_told_none(captured: Captured, session: AsyncSession, seeded: Seeded) -> None:
  await insert_cash_account(session, seeded.company_id, "1931", is_primary=True)
  # Another account, and another company's primary, are not the answer.
  await insert_cash_account(session, seeded.company_id, "1940")
  await insert_cash_account(session, (await seed_company(session)).company_id, "1920", is_primary=True)
  await create_rot_rut_payout_set_entry(session, seeded.company_id, seeded.user_id, {"paymentDate": "2026-07-10", "legs": LEGS})
  assert booked_lines(captured) == [{"account": "1931", "debit": 2500, "credit": 0}, {"account": "1513", "debit": 0, "credit": 2500}]


async def test_books_on_a_named_bank_account_without_reading_the_primary(captured: Captured) -> None:
  # No session: a read of cash_accounts would fail.
  await create_rot_rut_payout_set_entry(
    None,  # type: ignore[arg-type]
    "company-1",
    "user-1",
    {"paymentDate": "2026-07-10", "bankAccount": "1940", "legs": LEGS},
  )
  assert booked_lines(captured) == [{"account": "1940", "debit": 2500, "credit": 0}, {"account": "1513", "debit": 0, "credit": 2500}]


# kontantmetoden: a leg that recognises the deduction share

RECOGNITION: dict[str, Any] = {
  "amount": 3000,
  "lines": [
    {"account_number": "3001", "debit_amount": 0, "credit_amount": 2400, "line_description": "Försäljning faktura 1042, ROT-avdrag"},
    {"account_number": "2611", "debit_amount": 0, "credit_amount": 600, "line_description": "Utgående moms 25% faktura 1042, ROT-avdrag"},
  ],
}


@HEAD
async def test_books_revenue_and_moms_instead_of_1513_when_the_whole_leg_is_recognised(captured: Captured, session: AsyncSession, seeded: Seeded) -> None:
  await create_rot_rut_payout_entry(session, seeded.company_id, seeded.user_id, {**BASE, "amount": 3000, "recognition": RECOGNITION})
  assert booked_lines(captured) == [
    {"account": "1930", "debit": 3000, "credit": 0},
    {"account": "3001", "debit": 0, "credit": 2400},
    {"account": "2611", "debit": 0, "credit": 600},
  ]
  assert_balanced(captured)


@HEAD
async def test_clears_1513_with_the_rest_of_a_leg_that_also_pays_invoices_booked_on_1513(captured: Captured, session: AsyncSession, seeded: Seeded) -> None:
  await create_rot_rut_payout_set_entry(
    session,
    seeded.company_id,
    seeded.user_id,
    {"paymentDate": "2026-07-10", "legs": [{**BASE, "amount": 5000, "oreRounding": 0.4, "invoiceCount": 2, "recognition": RECOGNITION}]},
  )
  assert booked_lines(captured) == [
    {"account": "1930", "debit": 5000, "credit": 0},
    {"account": "3740", "debit": D("0.4"), "credit": 0},
    {"account": "1513", "debit": 0, "credit": D("2000.4")},
    {"account": "3001", "debit": 0, "credit": 2400},
    {"account": "2611", "debit": 0, "credit": 600},
  ]
  assert_balanced(captured)


@HEAD
async def test_refuses_a_recognition_above_the_leg_or_one_its_lines_do_not_carry_exactly(captured: Captured, session: AsyncSession, seeded: Seeded) -> None:
  for amount, recognition in ((2000, RECOGNITION), (3000, {**RECOGNITION, "amount": 2999})):
    with pytest.raises(ValueError, match="Invalid revenue recognition"):
      await create_rot_rut_payout_entry(session, seeded.company_id, seeded.user_id, {**BASE, "amount": amount, "recognition": recognition})
  assert captured.inputs == []
