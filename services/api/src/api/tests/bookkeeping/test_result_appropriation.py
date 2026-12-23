"""Port of src/lib/core/bookkeeping/__tests__/result-appropriation.test.ts against the real database.

The TS mocked getOpeningBalances (reports), createJournalEntry, fetchEntryLines and findNextPeriod. Here the period,
the company settings, the live omföring and the hand-booked dispositions are real rows the service reads; the
ingående balans (reports' getOpeningBalances) and createJournalEntry are replaced as the TS did, and findNextPeriod
where a preview case needs a next period.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine, result_appropriation
from api.bookkeeping.prior_result import carry_after_dispositions
from api.bookkeeping.result_appropriation import (
  generate_result_appropriation,
  plan_result_appropriation,
  post_result_appropriation,
  preview_result_appropriation,
)
from api.reports import service as reports
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.bookkeeping.year_end_fakes import install_year_end_fakes
from api.tests.fixtures.pg import Line, Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FAKE_ENTRY = {"id": "ra-1", "voucher_series": "A", "voucher_number": 2}


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  install_year_end_fakes(monkeypatch)


class Posts:
  def __init__(self) -> None:
    self.inputs: list[dict[str, Any]] = []

  async def __call__(self, session: Any, company_id: Any, user_id: Any, input_: dict[str, Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
    self.inputs.append(input_)
    return FAKE_ENTRY


@pytest.fixture
def posts(monkeypatch: pytest.MonkeyPatch) -> Posts:
  fake = Posts()
  monkeypatch.setattr(engine, "create_journal_entry", fake)
  return fake


class OpeningBalance:
  def __init__(self) -> None:
    self.calls = 0
    self.rows: dict[str, dict[str, float]] = {}

  async def __call__(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
    self.calls += 1
    return {"balances": self.rows, "obEntryId": "ob-1"}


@pytest.fixture
def ib(monkeypatch: pytest.MonkeyPatch) -> OpeningBalance:
  fake = OpeningBalance()
  monkeypatch.setattr(reports, "get_opening_balances", fake)
  return fake


def opening(ib: OpeningBalance, account: str, debit: float, credit: float) -> None:
  ib.rows = {account: {"debit": debit, "credit": credit}}


async def fy2025(session: AsyncSession, entity_type: str = "aktiebolag", *, settings: bool = True) -> Seeded:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type=entity_type)
  await insert_company_member(session, company_id, user_id, "owner")
  if settings:
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, entity_type) VALUES (:c, :u, :e)"), {"c": company_id, "u": user_id, "e": entity_type}
    )
  period_id = await insert_fiscal_period(session, user_id, company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="FY 2025")
  return Seeded(user_id, company_id, period_id)


async def entry(session: AsyncSession, s: Seeded, number: int, source_type: str, *lines: Line) -> UUID:
  return await insert_posted_journal_entry(session, s, voucher_number=number, entry_date=date(2025, 3, 1), source_type=source_type, lines=lines)


async def generate(session: AsyncSession, s: Seeded) -> Any:
  return await generate_result_appropriation(session, s.company_id, s.user_id, str(s.fiscal_period_id))


def lines_of(posts: Posts) -> list[tuple[str, float, float]]:
  return [(l["account_number"], l["debit_amount"], l["credit_amount"]) for l in posts.inputs[0]["lines"]]


class TestGenerateResultAppropriation:
  async def test_posts_dr_2069_cr_2068_for_an_ideell_forening_profit(self, session: AsyncSession, posts: Posts, ib: OpeningBalance) -> None:
    s = await fy2025(session, "ideell_forening")
    opening(ib, "2069", 0, 25000)
    assert await generate(session, s) == FAKE_ENTRY
    assert "2069 → 2068" in posts.inputs[0]["description"]
    assert lines_of(posts) == [("2069", 25000, 0), ("2068", 0, 25000)]

  async def test_posts_dr_2099_cr_2098_for_a_profit(self, session: AsyncSession, posts: Posts, ib: OpeningBalance) -> None:
    s = await fy2025(session)
    opening(ib, "2099", 0, 100000)
    assert await generate(session, s) == FAKE_ENTRY
    input_ = posts.inputs[0]
    assert (input_["source_type"], input_["entry_date"]) == ("result_appropriation", "2025-01-01")
    # No series: the engine takes the company's result_appropriation series, not a hardcoded A (accounted#58).
    assert "voucher_series" not in input_
    assert lines_of(posts) == [("2099", 100000, 0), ("2098", 0, 100000)]

  async def test_posts_dr_2098_cr_2099_for_a_loss(self, session: AsyncSession, posts: Posts, ib: OpeningBalance) -> None:
    s = await fy2025(session)
    opening(ib, "2099", 40000, 0)
    await generate(session, s)
    assert lines_of(posts) == [("2098", 40000, 0), ("2099", 0, 40000)]

  async def test_returns_null_for_a_non_aktiebolag_enskild_firma_without_posting(self, session: AsyncSession, posts: Posts, ib: OpeningBalance) -> None:
    s = await fy2025(session, "enskild_firma")
    assert await generate(session, s) is None
    assert posts.inputs == []
    assert ib.calls == 0

  async def test_is_idempotent_when_an_appropriation_entry_already_exists(self, session: AsyncSession, posts: Posts, ib: OpeningBalance) -> None:
    s = await fy2025(session)
    await entry(session, s, 1, "result_appropriation", Line("2099", debit_amount=5000), Line("2098", credit_amount=5000))
    assert await generate(session, s) is None
    assert posts.inputs == []
    assert ib.calls == 0

  async def test_idempotency_filter_is_posted_only_a_reversed_omforing_does_not_block(
    self, session: AsyncSession, posts: Posts, ib: OpeningBalance, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await fy2025(session)
    await insert_accounts(session, s.company_id, s.user_id, "2098", "2099")
    reversed_id = await entry(session, s, 1, "result_appropriation", Line("2099", debit_amount=470621.21), Line("2098", credit_amount=470621.21))
    await session.execute(
      text("INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number) VALUES (:c, :u, :p, 'A', 1)"),
      {"c": s.company_id, "u": s.user_id, "p": s.fiscal_period_id},
    )
    monkeypatch.undo()  # the real engine for the storno
    install_year_end_fakes(monkeypatch)
    await engine.reverse_entry(session, s.company_id, s.user_id, str(reversed_id))
    fake = Posts()
    monkeypatch.setattr(engine, "create_journal_entry", fake)
    monkeypatch.setattr(reports, "get_opening_balances", ib)
    opening(ib, "2099", 0, 470621.21)
    assert await generate(session, s) == FAKE_ENTRY
    assert [(l["account_number"], l["debit_amount"]) for l in fake.inputs[0]["lines"]][0] == ("2099", 470621.21)

  async def test_returns_null_when_2099_carries_no_ib_balance(self, session: AsyncSession, posts: Posts, ib: OpeningBalance) -> None:
    s = await fy2025(session)
    opening(ib, "1930", 5000, 0)
    assert await generate(session, s) is None
    assert posts.inputs == []

  async def test_falls_back_to_companies_entity_type_when_company_settings_is_missing(self, session: AsyncSession, posts: Posts, ib: OpeningBalance) -> None:
    s = await fy2025(session, settings=False)
    opening(ib, "2099", 0, 5000)
    assert await generate(session, s) == FAKE_ENTRY
    assert len(posts.inputs) == 1

  async def test_reclassifies_the_ib_2099_amount_only(self, session: AsyncSession, posts: Posts, ib: OpeningBalance) -> None:
    s = await fy2025(session)
    # This year's activity on 2099 (no disposition account in the verifikat) does not change the omföring.
    await entry(session, s, 1, "manual", Line("1930", debit_amount=7000), Line("2099", credit_amount=7000))
    opening(ib, "2099", 0, 80000)
    await generate(session, s)
    assert lines_of(posts) == [("2099", 80000, 0), ("2098", 0, 80000)]


class TestPlanOntoBalanseratResultat:
  """An SIE file's #IB can carry last year's result on 2091 already (sie-result-transfer.ts)."""

  async def test_moves_the_same_amount_off_2099_onto_2091_instead_of_2098_and_posts_it_as_the_close_does(
    self, session: AsyncSession, posts: Posts, ib: OpeningBalance
  ) -> None:
    s = await fy2025(session)
    opening(ib, "2099", 0, 48211.37)
    plan = await plan_result_appropriation(session, s.company_id, str(s.fiscal_period_id), to="retained")
    assert plan is not None
    assert (plan.result_account, plan.prior_result_account, plan.net, plan.amount) == ("2099", "2091", 48211.37, 48211.37)

    await post_result_appropriation(session, s.company_id, s.user_id, plan)
    assert lines_of(posts) == [("2099", 48211.37, 0), ("2091", 0, 48211.37)]
    input_ = posts.inputs[0]
    assert {k: input_[k] for k in ("description", "entry_date", "source_type", "fiscal_period_id")} == {
      "description": "Omföring av föregående års resultat (2099 → 2091)",
      "entry_date": "2025-01-01",
      "source_type": "result_appropriation",
      "fiscal_period_id": str(s.fiscal_period_id),
    }

  async def test_moves_a_loss_onto_2091_the_other_way_round(self, session: AsyncSession, posts: Posts, ib: OpeningBalance) -> None:
    s = await fy2025(session)
    opening(ib, "2099", 1204.5, 0)
    plan = await plan_result_appropriation(session, s.company_id, str(s.fiscal_period_id), to="retained")
    assert plan is not None
    assert (plan.prior_result_account, plan.net, plan.amount, plan.direction) == ("2091", -1204.5, 1204.5, "loss")
    assert [(l["account_number"], l["debit_amount"], l["credit_amount"]) for l in plan.lines] == [("2091", 1204.5, 0), ("2099", 0, 1204.5)]
    assert posts.inputs == []


class TestWithADispositionBookedByHand:
  async def test_posts_no_omforing_when_the_owner_already_moved_the_whole_prior_result(self, session: AsyncSession, posts: Posts, ib: OpeningBalance) -> None:
    s = await fy2025(session)
    opening(ib, "2099", 0, 30000)
    await entry(session, s, 12, "manual", Line("2099", debit_amount=30000), Line("2091", credit_amount=30000))
    assert await generate(session, s) is None
    assert posts.inputs == []

  async def test_counts_only_the_lines_that_move_the_carry(self, session: AsyncSession, posts: Posts, ib: OpeningBalance) -> None:
    s = await fy2025(session, "ideell_forening")
    opening(ib, "2069", 0, 30000)
    await entry(
      session,
      s,
      12,
      "manual",
      Line("2067", credit_amount=30000),
      Line("2069", debit_amount=30000),
      Line("2069", credit_amount=12000),
      Line("8999", debit_amount=12000),
    )
    assert await generate(session, s) is None
    assert posts.inputs == []

  async def test_carries_only_what_a_partial_hand_booked_disposition_left_on_2099(self, session: AsyncSession, posts: Posts, ib: OpeningBalance) -> None:
    s = await fy2025(session)
    opening(ib, "2099", 0, 30000)
    await entry(session, s, 12, "manual", Line("2099", debit_amount=10000), Line("2091", credit_amount=10000))
    await generate(session, s)
    assert lines_of(posts) == [("2099", 20000, 0), ("2098", 0, 20000)]

  async def test_treats_a_voided_disposition_as_none(self, session: AsyncSession, posts: Posts, ib: OpeningBalance) -> None:
    s = await fy2025(session)
    opening(ib, "2099", 0, 30000)
    await entry(session, s, 13, "storno", Line("2099", credit_amount=30000), Line("2091", debit_amount=30000))
    await generate(session, s)
    assert lines_of(posts)[0] == ("2099", 30000, 0)

  async def test_does_not_count_a_manual_2099_booking_without_a_disposition_account(self, session: AsyncSession, posts: Posts, ib: OpeningBalance) -> None:
    s = await fy2025(session)
    opening(ib, "2099", 0, 30000)
    await entry(session, s, 14, "manual", Line("2099", credit_amount=5000), Line("1930", debit_amount=5000))
    await generate(session, s)
    assert lines_of(posts)[0] == ("2099", 30000, 0)


def closing(entity_type: str, projected_ib_net: float, period_id: str = "00000000-0000-4000-8000-000000002024") -> dict[str, Any]:
  return {"period_id": period_id, "period_end": "2024-12-31", "entity_type": entity_type, "projected_ib_net": projected_ib_net}


def next_period(monkeypatch: pytest.MonkeyPatch, s: Seeded | None) -> list[Any]:
  calls: list[Any] = []

  async def fake(*args: Any) -> dict[str, Any] | None:
    calls.append(args)
    return {"id": str(s.fiscal_period_id), "period_start": "2025-01-01"} if s is not None else None

  monkeypatch.setattr(result_appropriation, "find_next_period", fake)
  return calls


class TestPreviewResultAppropriation:
  async def test_discloses_dr_2099_cr_2098_for_an_aktiebolag_profit_dated_the_day_after_the_close(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await fy2025(session)
    next_period(monkeypatch, None)
    assert await preview_result_appropriation(session, s.company_id, **closing("aktiebolag", 150000)) == {
      "from_account": "2099",
      "to_account": "2098",
      "amount": 150000,
      "direction": "profit",
      "entry_date": "2025-01-01",
      "skipped_reason": None,
      "disposed_by": [],
    }

  async def test_discloses_2069_to_2068_for_an_ideell_forening_a_loss_as_direction_loss(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await fy2025(session, "ideell_forening")
    next_period(monkeypatch, None)
    result = await preview_result_appropriation(session, s.company_id, **closing("ideell_forening", -4000))
    assert result is not None
    assert (result["from_account"], result["to_account"], result["amount"], result["direction"], result["skipped_reason"]) == (
      "2069",
      "2068",
      4000,
      "loss",
      None,
    )

  async def test_discloses_the_skip_when_the_next_period_already_disposes_the_result(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await fy2025(session, "ideell_forening")
    next_period(monkeypatch, s)
    await entry(
      session,
      s,
      1172,
      "manual",
      Line("2067", credit_amount="35059.47"),
      Line("2069", debit_amount="35059.47"),
      Line("2069", credit_amount="10612.53"),
      Line("8999", debit_amount="10612.53"),
    )
    assert await preview_result_appropriation(session, s.company_id, **closing("ideell_forening", 35059.47)) == {
      "from_account": "2069",
      "to_account": "2068",
      "amount": 0,
      "direction": "profit",
      "entry_date": "2025-01-01",
      "skipped_reason": "already_disposed",
      "disposed_by": ["A1172"],
    }

  async def test_agrees_with_the_close_what_the_preview_skips_the_omforing_does_not_book(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, posts: Posts, ib: OpeningBalance
  ) -> None:
    s = await fy2025(session, "ideell_forening")
    next_period(monkeypatch, s)
    await entry(session, s, 1172, "manual", Line("2067", credit_amount="35059.47"), Line("2069", debit_amount="35059.47"))
    preview = await preview_result_appropriation(session, s.company_id, **closing("ideell_forening", 35059.47))
    opening(ib, "2069", 0, 35059.47)
    assert preview is not None
    assert preview["skipped_reason"] == "already_disposed"
    assert await generate(session, s) is None
    assert posts.inputs == []

  async def test_discloses_only_what_a_partial_disposition_in_the_next_period_left(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await fy2025(session)
    next_period(monkeypatch, s)
    await entry(session, s, 12, "manual", Line("2099", debit_amount=10000), Line("2091", credit_amount=10000))
    result = await preview_result_appropriation(session, s.company_id, **closing("aktiebolag", 30000))
    assert result is not None
    assert (result["amount"], result["skipped_reason"], result["disposed_by"]) == (20000, None, ["A12"])

  async def test_discloses_the_skip_when_a_live_omforing_is_already_booked_in_the_next_period(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await fy2025(session)
    next_period(monkeypatch, s)
    await entry(session, s, 1, "result_appropriation", Line("2099", debit_amount=30000), Line("2098", credit_amount=30000))
    result = await preview_result_appropriation(session, s.company_id, **closing("aktiebolag", 30000))
    assert result is not None
    assert (result["amount"], result["skipped_reason"]) == (0, "already_booked")

  async def test_is_null_for_an_enskild_firma_and_when_there_is_nothing_to_move(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await fy2025(session)
    calls = next_period(monkeypatch, None)
    assert await preview_result_appropriation(session, s.company_id, **closing("enskild_firma", 50000)) is None
    assert await preview_result_appropriation(session, s.company_id, **closing("aktiebolag", 0.004)) is None
    assert calls == []


class TestCarryAfterDispositionsMovedOffTooOften:
  async def test_reports_what_went_beyond_the_carry_and_leaves_nothing_for_another_omforing(self, session: AsyncSession) -> None:
    s = await fy2025(session)
    await entry(session, s, 181, "result_appropriation", Line("2099", debit_amount="151986.05"), Line("2098", credit_amount="151986.05"))
    await entry(session, s, 176, "import", Line("2091", credit_amount="151178.05"), Line("2099", debit_amount="151178.05"))
    carry = await carry_after_dispositions(session, s.company_id, str(s.fiscal_period_id), "aktiebolag", 151986.05)
    assert carry is not None
    assert (carry.ib_net, carry.remaining, carry.over_moved) == (151986.05, 0, -151178.05)
    # The vouchers come in line-id order, as fetchEntryLines sorted them: random uuids here, a fixed queue in the TS.
    assert sorted(carry.moved_by) == ["A176", "A181"]

  async def test_reports_no_over_move_for_a_carry_disposed_exactly_once(self, session: AsyncSession) -> None:
    s = await fy2025(session)
    await entry(session, s, 181, "result_appropriation", Line("2099", debit_amount="151986.05"), Line("2098", credit_amount="151986.05"))
    carry = await carry_after_dispositions(session, s.company_id, str(s.fiscal_period_id), "aktiebolag", 151986.05)
    assert carry is not None
    assert (carry.remaining, carry.over_moved) == (0, 0)
