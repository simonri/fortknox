"""Port of src/lib/core/bookkeeping/__tests__/result-appropriation-repair.test.ts (14 cases; the it.each is 1) against
api.bookkeeping.result_appropriation_repair.

classify_historical_result_repair and get_historical_result_repair_scope_error are pure, as in the TS. The membership
check runs against real company_members rows (the TS mocked the supabase chain); the lookup failure is a session
whose read raises. Extra cases run assess_historical_result_repair / post_historical_result_repair on real rows.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping import result_appropriation_repair as repair
from api.bookkeeping.result_appropriation_repair import (
  HistoricalResultRepairSnapshot,
  assert_repair_attribution_user,
  classify_historical_result_repair,
  get_historical_result_repair_scope_error,
)
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.bookkeeping.journal_fixtures import entry
from api.tests.fixtures.pg import Line, Seeded, insert_user, seed_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


def snapshot(**overrides: Any) -> HistoricalResultRepairSnapshot:
  base = HistoricalResultRepairSnapshot(
    company_id="company-1",
    period_id="period-2025",
    period_name="2025",
    period_start="2025-01-01",
    entity_type="aktiebolag",
    is_closed=False,
    locked_at=None,
    opening_balance_entry_id="opening-1",
    opening_balance_entry_valid=True,
    opening_balance_voucher_label="A1",
    required_accounts_active=True,
    existing_posted_appropriation=False,
    result_account_lines=[{"journal_entry_id": "opening-1", "debit_amount": 0, "credit_amount": 125_000}],
  )
  return replace(base, **overrides)


def _line(entry_id: str, debit: Any, credit: Any) -> dict[str, Any]:
  return {"journal_entry_id": entry_id, "debit_amount": debit, "credit_amount": credit}


def _sides(lines: list[dict[str, Any]]) -> list[tuple[str, Decimal, Decimal]]:
  return [(ln["account_number"], ln["debit_amount"], ln["credit_amount"]) for ln in lines]


class TestClassifyHistoricalResultRepair:
  def test_plans_the_current_posted_profit_from_2099_to_2098_when_it_still_equals_the_explicit_opening_balance(self) -> None:
    result = classify_historical_result_repair(snapshot())
    assert result.status == "safe"
    assert result.reason == "ready"
    assert result.opening_net == 125_000
    assert result.current_net == 125_000
    assert result.plan is not None
    assert result.plan.direction == "profit"
    assert _sides(result.plan.lines) == [("2099", 125_000, 0), ("2098", 0, 125_000)]
    assert result.plan.opening_balance_entry_id == "opening-1"
    assert result.plan.opening_balance_voucher_label == "A1"

  def test_plans_the_current_posted_loss_in_the_opposite_direction(self) -> None:
    result = classify_historical_result_repair(snapshot(result_account_lines=[_line("opening-1", 42_500.25, 0)]))
    assert result.status == "safe"
    assert result.plan is not None
    assert result.plan.direction == "loss"
    assert result.plan.amount == Decimal("42500.25")
    assert _sides(result.plan.lines) == [("2098", Decimal("42500.25"), 0), ("2099", 0, Decimal("42500.25"))]

  def test_skips_an_already_disposed_result_when_current_posted_2099_is_zero(self) -> None:
    result = classify_historical_result_repair(snapshot(result_account_lines=[_line("opening-1", 0, 125_000), _line("manual-disposition", 125_000, 0)]))
    assert (result.status, result.reason, result.opening_net, result.current_net, result.plan) == ("skipped", "already_disposed", 125_000, 0, None)

  def test_sends_a_changed_current_balance_to_manual_review_instead_of_moving_the_frozen_opening_amount(self) -> None:
    result = classify_historical_result_repair(snapshot(result_account_lines=[_line("opening-1", 0, 125_000), _line("later-2099-entry", 25_000, 0)]))
    assert (result.status, result.reason, result.opening_net, result.current_net, result.non_opening_activity_entries, result.plan) == (
      "manual_review",
      "current_balance_differs",
      125_000,
      100_000,
      1,
      None,
    )

  def test_treats_offsetting_non_opening_2099_activity_as_ambiguous_even_when_the_net_still_matches(self) -> None:
    result = classify_historical_result_repair(
      snapshot(result_account_lines=[_line("opening-1", 0, 125_000), _line("later-debit", 10_000, 0), _line("later-credit", 0, 10_000)])
    )
    assert (result.status, result.reason, result.opening_net, result.current_net, result.non_opening_activity_entries, result.plan) == (
      "manual_review",
      "intervening_2099_activity",
      125_000,
      125_000,
      2,
      None,
    )

  @pytest.mark.parametrize(
    ("overrides", "status", "reason"),
    [
      pytest.param({"opening_balance_entry_id": None}, "manual_review", "missing_explicit_opening_balance", id="missing opening-balance pointer"),
      pytest.param({"opening_balance_entry_valid": False}, "manual_review", "invalid_opening_balance_entry", id="invalid opening-balance entry"),
      pytest.param({"required_accounts_active": False}, "manual_review", "missing_required_accounts", id="missing required BAS account"),
      pytest.param({"existing_posted_appropriation": True}, "skipped", "already_corrected", id="existing posted correction"),
      pytest.param({"is_closed": True}, "skipped", "period_closed", id="closed period"),
      pytest.param({"locked_at": "2025-06-01T00:00:00Z"}, "skipped", "period_locked", id="locked period"),
      pytest.param({"entity_type": "enskild_firma"}, "skipped", "non_aktiebolag", id="enskild firma"),
    ],
  )
  def test_does_not_auto_post(self, overrides: dict[str, Any], status: str, reason: str) -> None:
    result = classify_historical_result_repair(snapshot(**overrides))
    assert result.status == status
    assert result.reason == reason
    assert result.plan is None

  def test_treats_an_ekonomisk_forening_like_an_aktiebolag_the_same_2099_2098_chain(self) -> None:
    ab = classify_historical_result_repair(snapshot())
    forening = classify_historical_result_repair(snapshot(entity_type="ekonomisk_forening"))
    assert forening.status == ab.status
    assert forening.reason == ab.reason
    ideell = classify_historical_result_repair(snapshot(entity_type="ideell_forening"))
    assert (ideell.status, ideell.reason) == ("skipped", "non_aktiebolag")

  def test_skips_an_explicit_zero_opening_result(self) -> None:
    result = classify_historical_result_repair(snapshot(result_account_lines=[_line("opening-1", 0, 0)]))
    assert (result.status, result.reason, result.plan) == ("skipped", "no_result_to_move", None)


class _FailingRead:
  """A session whose reads fail as a dropped connection does (the TS mocked maybeSingle resolving an error)."""

  @asynccontextmanager
  async def begin_nested(self) -> AsyncIterator[None]:
    yield

  async def execute(self, *_: Any, **__: Any) -> Any:
    raise DBAPIError("SELECT", {}, Exception("connection reset"))


@pytest.mark.asyncio
class TestAssertRepairAttributionUser:
  async def test_accepts_a_user_with_a_membership_row_in_the_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await assert_repair_attribution_user(session, s.company_id, s.user_id) is None

  async def test_refuses_to_attribute_the_entry_to_a_non_member(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    outsider = await insert_user(session)
    with pytest.raises(RuntimeError, match="not a member of company"):
      await assert_repair_attribution_user(session, s.company_id, outsider)

  async def test_surfaces_membership_lookup_failures_instead_of_posting_blind(self) -> None:
    with pytest.raises(RuntimeError, match="^Failed to verify company membership: connection reset$"):
      await assert_repair_attribution_user(_FailingRead(), "company-1", "user-1")  # type: ignore[arg-type]


class TestGetHistoricalResultRepairScopeError:
  def test_allows_global_and_company_scoped_dry_runs(self) -> None:
    assert get_historical_result_repair_scope_error(commit=False) is None
    assert get_historical_result_repair_scope_error(commit=False, company_id="company-1") is None

  def test_requires_a_company_when_a_dry_run_targets_one_period(self) -> None:
    assert get_historical_result_repair_scope_error(commit=False, period_id="period-1") == "--period-id requires --company-id"

  def test_requires_one_exact_company_period_and_user_for_commit_mode(self) -> None:
    error = get_historical_result_repair_scope_error(commit=True, company_id="company-1")
    assert error is not None and "--commit requires" in error
    assert get_historical_result_repair_scope_error(commit=True, company_id="company-1", period_id="period-1", user_id="user-1") is None


# ── extra: assess / post on real rows ─────────────────────────────────────────────────────────────────────────


@pytest.fixture
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


async def _opening_year(session: AsyncSession, *, amount: int = 125_000, label_number: int = 1, series: str = "A") -> tuple[Seeded, Any]:
  """An aktiebolag's open 2026 with an explicit opening balance carrying `amount` on 2099 (credit = profit)."""
  s = await seed_company(session)
  await session.execute(
    text(
      "INSERT INTO company_settings (user_id, company_id, entity_type) VALUES (:u, :c, 'aktiebolag')"
      + " ON CONFLICT (company_id) DO UPDATE SET entity_type = 'aktiebolag'"
    ),
    {"u": s.user_id, "c": s.company_id},
  )
  await insert_accounts(session, s.company_id, s.user_id, "1930", "2098", "2099")
  opening = await entry(
    session,
    s,
    number=label_number,
    series=series,
    entry_date="2026-01-01",
    source_type="opening_balance",
    description="Ingående balans",
    lines=(Line("1930", debit_amount=amount), Line("2099", credit_amount=amount)),
  )
  await session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": opening, "p": s.fiscal_period_id})
  return s, opening


@pytest.mark.asyncio
@pytest.mark.usefixtures("_owners")
class TestAssessAndPostOnRealRows:
  async def test_assess_reads_the_period_and_plans_the_omforing(self, session: AsyncSession) -> None:
    s, opening = await _opening_year(session)
    result = await repair.assess_historical_result_repair(session, s.company_id, s.fiscal_period_id)
    assert (result.status, result.reason, result.opening_net, result.current_net) == ("safe", "ready", 125_000, 125_000)
    assert result.plan is not None
    assert (result.plan.opening_balance_entry_id, result.plan.opening_balance_voucher_label, result.plan.period_start) == (str(opening), "A1", "2026-01-01")

  @pytest.mark.parametrize(("series", "number", "label"), [("b", 7, "B7"), ("", 7, "A7"), ("A", 0, "-")])
  async def test_assess_labels_the_opening_verifikat_with_format_voucher(self, session: AsyncSession, series: str, number: int, label: str) -> None:
    s, _ = await _opening_year(session, series=series, label_number=number)
    result = await repair.assess_historical_result_repair(session, s.company_id, s.fiscal_period_id)
    assert result.plan is not None
    assert result.plan.opening_balance_voucher_label == label

  async def test_assess_skips_a_company_without_a_settings_form(self, session: AsyncSession) -> None:
    s, _ = await _opening_year(session)
    await session.execute(text("UPDATE company_settings SET entity_type = NULL WHERE company_id = :c"), {"c": s.company_id})
    result = await repair.assess_historical_result_repair(session, s.company_id, s.fiscal_period_id)
    assert (result.status, result.reason) == ("skipped", "non_aktiebolag")

  async def test_assess_raises_on_an_unknown_period(self, session: AsyncSession) -> None:
    s, _ = await _opening_year(session)
    with pytest.raises(RuntimeError, match="^Failed to read fiscal period: "):
      await repair.assess_historical_result_repair(session, s.company_id, uuid4())

  async def test_post_books_the_omforing_with_the_opening_balance_as_underlag(self, session: AsyncSession) -> None:
    s, opening = await _opening_year(session)
    assessment, posted = await repair.post_historical_result_repair(session, s.company_id, s.user_id, s.fiscal_period_id)
    assert assessment.status == "safe"
    assert posted is not None
    assert posted["status"] == "posted"
    assert (posted["source_type"], posted["source_id"], posted["voucher_series"], posted["entry_date"]) == (
      "result_appropriation",
      str(opening),
      # The company's result_appropriation series.
      "I",
      "2026-01-01",
    )
    assert posted["description"] == "Omföring av föregående års resultat (2099 → 2098)"
    assert posted["notes"] == (f"Underlag: ingående balans, verifikat A1 ({opening}). Historisk rättelse av kvarliggande föregående års resultat på 2099.")
    assert [(ln["account_number"], ln["debit_amount"], ln["credit_amount"]) for ln in posted["lines"]] == [("2099", 125_000, 0), ("2098", 0, 125_000)]
    # Re-running is a no-op: the posted omföring is the existing appropriation.
    again, none = await repair.post_historical_result_repair(session, s.company_id, s.user_id, s.fiscal_period_id)
    assert (again.status, again.reason, none) == ("skipped", "already_corrected", None)

  async def test_post_refuses_a_non_member_before_reading_anything(self, session: AsyncSession) -> None:
    s, _ = await _opening_year(session)
    outsider = await insert_user(session)
    with pytest.raises(RuntimeError, match="refusing to attribute the repair entry"):
      await repair.post_historical_result_repair(session, s.company_id, outsider, s.fiscal_period_id)
    count = (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": s.company_id})).scalar_one()
    assert count == 1
