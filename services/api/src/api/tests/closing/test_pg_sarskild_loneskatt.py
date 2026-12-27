"""Port of src/lib/bokslut/__tests__/sarskild-loneskatt-calculator.test.ts (16 cases), over posted, reversed, draft and cancelled
entries in Postgres."""

from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.slp_lines import SLP_RATE
from api.closing.sarskild_loneskatt import calculate_sarskild_loneskatt
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_fiscal_period, insert_lines, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def balanced(*debits: tuple[str, int]) -> list[Line]:
  """The lines, a negative amount as a credit, against 1930."""
  lines = [Line(account, debit_amount=max(amount, 0), credit_amount=max(-amount, 0)) for account, amount in debits if amount]
  paid = sum(amount for _, amount in debits)
  return [*lines, Line("1930", debit_amount=max(-paid, 0), credit_amount=max(paid, 0))] if paid else lines


class Books:
  def __init__(self, session: AsyncSession, seed: Seeded) -> None:
    self.session, self.seed, self.vouchers = session, seed, 0

  async def post(self, lines: Sequence[Line], *, reverses_id: UUID | None = None, seed: Seeded | None = None) -> UUID:
    self.vouchers += 1
    at = seed or self.seed
    day = await self.session.scalar(text("SELECT period_start FROM fiscal_periods WHERE id = :id"), {"id": at.fiscal_period_id})
    return await insert_posted_journal_entry(self.session, at, voucher_number=self.vouchers, lines=lines, reverses_id=reverses_id, entry_date=day)

  async def pension(self, pension: int, slp: int = 0, *, seed: Seeded | None = None) -> UUID:
    return await self.post(balanced(("7412", pension), ("7533", slp)), seed=seed)

  async def reverse(self, original: UUID, pension: int, slp: int = 0, *, seed: Seeded | None = None) -> None:
    storno = await self.post(balanced(("7412", -pension), ("7533", -slp)), reverses_id=original, seed=seed)
    await self.session.execute(
      text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :storno WHERE id = :id"), {"storno": storno, "id": original}
    )

  async def unposted(self, status: str, pension: int) -> None:
    entry_id = await insert_draft_journal_entry(self.session, self.seed)
    await insert_lines(self.session, entry_id, balanced(("7412", pension)))
    if status != "draft":
      await self.session.execute(text("UPDATE journal_entries SET status = :status WHERE id = :id"), {"status": status, "id": entry_id})

  async def slp(self, **input_: Any) -> dict[str, Any] | None:
    return await calculate_sarskild_loneskatt(self.session, self.seed.company_id, str(self.seed.fiscal_period_id), input_)


@pytest_asyncio.fixture
async def books(session: AsyncSession) -> Books:
  return Books(session, await seed_company(session))


def owed(result: dict[str, Any] | None) -> Any:
  return result["amount"] if result else 0


async def test_applies_24_26_percent_to_pension_costs_and_posts_7533_2514(books: Books) -> None:
  await books.post(balanced(("7410", 50_000)))
  await books.post(balanced(("7410", 30_000)))
  result = await books.slp()
  assert result is not None
  assert result["amount"] == 19_408
  assert [line["account_number"] for line in result["lines"]] == ["7533", "2514"]


async def test_returns_none_when_there_are_no_pension_costs(books: Books) -> None:
  assert await books.slp() is None


async def test_honors_the_manual_adjustment_for_a_pensionsavsattning_on_2210(books: Books) -> None:
  assert owed(await books.slp(manualAdjustment=100_000)) == 24_260


async def test_nets_debits_against_credits(books: Books) -> None:
  # A refund of a pension premium reduces the base to 40 000.
  await books.post(balanced(("7410", 50_000)))
  await books.post(balanced(("7410", -10_000)))
  assert owed(await books.slp()) == 9_704


async def test_subtracts_slp_already_posted_to_7533_during_the_year(books: Books) -> None:
  # 40 000 of the premiums were flagged apply_slp on supplier invoices, so 9 704 kr already sits on 7533.
  await books.post(balanced(("7412", 100_000), ("7533", 9_704)))
  result = await books.slp()
  assert result is not None
  assert result["amount"] == 14_556
  # Posted 7533 never shrinks the SLP base, only the proposal.
  assert (result["computation"]["slpAlreadyPosted"], result["computation"]["base"]) == (9_704, 100_000)


@pytest.mark.parametrize("provisioned", [pytest.param(2_426, id="fully provisioned"), pytest.param(5_000, id="7533 above the computed SLP")])
async def test_never_proposes_a_zero_or_negative_disposition(books: Books, provisioned: int) -> None:
  await books.post(balanced(("7412", 10_000), ("7533", provisioned)))
  assert await books.slp() is None


async def test_nets_7533_credits(books: Books) -> None:
  await books.post(balanced(("7412", 10_000), ("7533", 2_426)))
  await books.post(balanced(("7533", -2_426)))
  assert owed(await books.slp()) == 2_426


async def test_exposes_the_slp_rate_constant() -> None:
  assert SLP_RATE == 0.2426


class TestReversalsAndCorrections:
  @staticmethod
  def assert_proposes(result: dict[str, Any] | None, amount: int, pension_costs: int) -> None:
    assert result is not None
    assert (result["amount"], result["computation"]["pensionCostsBooked"], result["computation"]["slpAlreadyPosted"]) == (amount, pension_costs, 0)
    assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in result["lines"]] == [
      ("7533", amount, 0),
      ("2514", 0, amount),
    ]

  async def test_a_reversal_does_not_erase_a_separate_pension_expense(self, books: Books) -> None:
    await books.pension(10_000)
    await books.reverse(await books.pension(20_000), 20_000)
    self.assert_proposes(await books.slp(), 2_426, 10_000)

  async def test_a_correction_uses_the_replacement_pension_expense(self, books: Books) -> None:
    await books.reverse(await books.pension(10_000), 10_000)
    await books.pension(15_000)
    self.assert_proposes(await books.slp(), 3_639, 15_000)

  async def test_reversing_an_slp_provision_does_not_double_the_next_proposal(self, books: Books) -> None:
    await books.pension(10_000)
    await books.reverse(await books.pension(0, 2_426), 0, 2_426)
    self.assert_proposes(await books.slp(), 2_426, 10_000)

  async def test_an_imported_pair_with_both_entries_posted_still_nets_to_zero(self, books: Books) -> None:
    for pension in (10_000, 20_000, -20_000):
      await books.pension(pension)
    self.assert_proposes(await books.slp(), 2_426, 10_000)

  async def test_a_full_reversal_with_no_remaining_pension_costs_proposes_nothing(self, books: Books) -> None:
    await books.reverse(await books.pension(10_000), 10_000)
    assert await books.slp() is None

  async def test_a_corrected_and_fully_provisioned_expense_proposes_nothing(self, books: Books) -> None:
    await books.reverse(await books.pension(10_000, 2_426), 10_000, 2_426)
    await books.pension(15_000, 3_639)
    assert await books.slp() is None

  async def test_company_period_draft_and_cancelled_exclusions_remain_intact(self, books: Books) -> None:
    session, seed = books.session, books.seed
    await books.pension(10_000)
    other_period = await insert_fiscal_period(session, seed.user_id, seed.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31))
    for elsewhere in (await seed_company(session), Seeded(seed.user_id, seed.company_id, other_period)):
      await books.pension(20_000, seed=elsewhere)
      reversed_there = await books.pension(30_000, seed=elsewhere)
      await books.reverse(reversed_there, 30_000, seed=elsewhere)
    await books.unposted("draft", 60_000)
    await books.unposted("cancelled", 70_000)
    self.assert_proposes(await books.slp(), 2_426, 10_000)
