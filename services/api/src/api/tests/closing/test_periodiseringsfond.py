"""Port of src/lib/bokslut/__tests__/periodiseringsfond-service.test.ts (42 cases). The fonder are read from planted entry lines, as
Accounted's test does, and once from Postgres for the scope of the read."""

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.closing import periodiseringsfond
from api.closing.periodiseringsfond import (
  PFOND_AB_RATE,
  PFOND_MAX_HOLD_YEARS,
  SchablonintaktRateNotConfiguredError,
  get_periodiseringsfond_cohort_account,
  get_schablonintakt_rate,
  list_existing_periodiseringsfonder,
  propose_ateforing,
  propose_avsattning,
  resolve_schablonintakt_rate,
)
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type Row = dict[str, Any]

D = Decimal


def fond(account: str, cohort_year: int | None, balance: int, opening_balance: int | None = None, *, must_return: bool = False) -> Row:
  return {
    "account_number": account,
    "cohort_year": cohort_year,
    "balance": D(balance),
    "opening_balance": D(balance if opening_balance is None else opening_balance),
    "must_return_this_year": must_return,
  }


class TestCohortAccount:
  def test_maps_the_fiscal_year_to_the_bas_212x_account(self) -> None:
    assert [get_periodiseringsfond_cohort_account(year) for year in (2020, 2025, 2026, 2027)] == ["2120", "2125", "2126", "2127"]

  def test_returns_2129_for_2019_per_the_bas_collision_rule(self) -> None:
    assert get_periodiseringsfond_cohort_account(2019) == "2129"


class TestSchablonintaktRate:
  def test_returns_the_slr_for_known_closing_years(self) -> None:
    # IL 30 kap 6a §: the SLR itself, not SLR + 1 pp.
    assert [get_schablonintakt_rate(year) for year in (2025, 2026)] == [D("0.0196"), D("0.0255")]

  def test_covers_every_closing_year_since_the_100_percent_of_slr_rule_floored_at_half_a_percent(self) -> None:
    rates = [get_schablonintakt_rate(year) for year in range(2020, 2025)]
    assert rates == [D("0.005"), D("0.005"), D("0.005"), D("0.0194"), D("0.0262")]

  # 2019 closings can be brutet år under the old 72 %-of-SLR factor: kept unmapped.
  @pytest.mark.parametrize("year", [2019, 2030])
  def test_fails_closed_for_unmapped_years_with_a_registry_coded_error(self, year: int) -> None:
    with pytest.raises(SchablonintaktRateNotConfiguredError, match="not configured") as raised:
      get_schablonintakt_rate(year)
    assert (raised.value.code, raised.value.fiscal_year) == ("SCHABLONINTAKT_RATE_NOT_CONFIGURED", year)


class TestResolveSchablonintaktRate:
  def test_returns_0_without_consulting_the_table_when_no_fond_has_an_opening_balance(self) -> None:
    assert resolve_schablonintakt_rate(2019, []) == 0
    assert resolve_schablonintakt_rate(2030, []) == 0
    # A fond avsatt in this bokslut yields no schablonintäkt either.
    assert resolve_schablonintakt_rate(2030, [fond("2120", 2020, 0)]) == 0

  def test_returns_the_table_rate_when_a_fond_carried_an_opening_balance(self) -> None:
    assert resolve_schablonintakt_rate(2024, [fond("2120", 2020, 100_000)]) == D("0.0262")

  def test_still_fails_closed_for_an_unmapped_year_when_fonder_exist(self) -> None:
    with pytest.raises(SchablonintaktRateNotConfiguredError):
      resolve_schablonintakt_rate(2030, [fond("2120", 2020, 100_000)])

  def test_prefers_a_caller_supplied_override_regardless_of_the_table(self) -> None:
    assert resolve_schablonintakt_rate(2030, [fond("2120", 2020, 100_000)], D("0.03")) == D("0.03")
    assert resolve_schablonintakt_rate(2024, [], D("0.03")) == D("0.03")


def avsattning(base: int, fiscal_year: int = 2025, **options: Any) -> Row | None:
  return propose_avsattning({"skattemassigt_resultat_before_avsattning": base, "fiscal_year": fiscal_year, **options})


def proposed(result: Row | None) -> Row:
  assert result is not None
  return result


class TestProposeAvsattning:
  def test_caps_the_avsattning_at_25_percent_of_the_base(self) -> None:
    result = proposed(avsattning(400_000, desired_amount=200_000))
    assert result["amount"] == 100_000
    assert len(result["warnings"]) == 1
    assert "25 %" in result["warnings"][0]
    assert [line["account_number"] for line in result["lines"]] == ["8811", "2125"]

  def test_defaults_to_the_maximum_when_the_desired_amount_is_omitted(self) -> None:
    result = proposed(avsattning(400_000))
    assert (result["amount"], result["warnings"]) == (100_000, [])

  def test_honors_a_smaller_desired_amount(self) -> None:
    result = proposed(avsattning(400_000, desired_amount=30_000))
    assert (result["amount"], result["warnings"]) == (30_000, [])

  def test_returns_none_when_the_base_is_negative(self) -> None:
    assert avsattning(-100_000) is None

  def test_returns_none_when_the_desired_amount_is_zero(self) -> None:
    assert avsattning(400_000, desired_amount=0) is None

  def test_emits_balanced_lines(self) -> None:
    lines = proposed(avsattning(400_000, 2026))["lines"]
    assert len(lines) == 2
    assert sum(line["debit_amount"] for line in lines) == sum(line["credit_amount"] for line in lines) == 100_000
    assert lines[1]["account_number"] == "2126"

  def test_uses_the_fiscal_year_for_the_cohort_account(self) -> None:
    assert proposed(avsattning(100_000, 2027))["lines"][1]["account_number"] == "2127"

  def test_reduces_the_headroom_by_an_already_provisioned_current_year_fond(self) -> None:
    assert proposed(avsattning(400_000, already_provisioned=60_000))["amount"] == 40_000

  # 150 000: a legacy double booking must not propose more either.
  @pytest.mark.parametrize("provisioned", [100_000, 150_000])
  def test_returns_none_when_the_year_cap_is_already_provisioned(self, provisioned: int) -> None:
    assert avsattning(400_000, already_provisioned=provisioned) is None

  def test_caps_an_explicit_desired_amount_to_the_remaining_headroom_with_a_warning(self) -> None:
    result = proposed(avsattning(400_000, desired_amount=80_000, already_provisioned=60_000))
    assert result["amount"] == 40_000
    assert len(result["warnings"]) == 1
    assert "redan avsatt" in result["warnings"][0]


def ateforing(*fonder: Row, rate: str = "0.03", **returns: int) -> Row:
  return propose_ateforing(fonder, {"schablonintakt_rate": D(rate), "returns": {account.removeprefix("on_"): amount for account, amount in returns.items()}})


class TestProposeAteforing:
  def test_forces_full_reversal_of_six_year_old_fonder_and_marks_them_required(self) -> None:
    result = ateforing(fond("2120", 2020, 50_000, must_return=True))
    (proposal,) = result["proposals"]
    assert (proposal["amount"], proposal["required"], result["schablonintaktAmount"]) == (50_000, True, 1_500)
    assert "6-årsgränsen" in proposal["warnings"][0]

  def test_skips_non_mandatory_fonder_when_no_return_is_requested(self) -> None:
    # The schablonintäkt is computed regardless of the return decision.
    assert ateforing(fond("2122", 2022, 100_000)) == {"proposals": [], "schablonintaktAmount": 3_000}

  def test_returns_the_requested_optional_amount_when_the_user_opts_in(self) -> None:
    (proposal,) = ateforing(fond("2123", 2023, 80_000), on_2123=50_000)["proposals"]
    assert (proposal["amount"], proposal["required"]) == (50_000, False)

  def test_caps_optional_returns_to_the_actual_balance(self) -> None:
    assert ateforing(fond("2124", 2024, 30_000), on_2124=100_000)["proposals"][0]["amount"] == 30_000

  def test_emits_balanced_lines(self) -> None:
    lines = ateforing(fond("2120", 2020, 50_000, must_return=True))["proposals"][0]["lines"]
    assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines] == [("2120", 50_000, 0), ("8819", 0, 50_000)]

  def test_never_proposes_a_return_for_zero_or_negative_closing_balances(self) -> None:
    result = ateforing(fond("2125", 2025, -396_459, 0), fond("2120", 2020, 0, must_return=True))
    assert result == {"proposals": [], "schablonintaktAmount": 0}

  def test_computes_the_schablonintakt_on_opening_balances(self) -> None:
    # Avsatt in this bokslut: none; held all year: in full; fully återförd during the year: still due.
    result = ateforing(fond("2125", 2025, 200_000, 0), fond("2123", 2023, 100_000), fond("2120", 2020, 0, 50_000, must_return=True))
    assert result == {"proposals": [], "schablonintaktAmount": 4_500}

  def test_exposes_the_constants_used_by_callers(self) -> None:
    assert (PFOND_AB_RATE, PFOND_MAX_HOLD_YEARS) == (D("0.25"), 6)


class TestAFondWithoutACohortYear:
  def test_is_never_forced_back_and_counts_in_the_schablonintakt(self) -> None:
    assert ateforing(fond("2110", None, 50_000), rate="0.02") == {"proposals": [], "schablonintaktAmount": 1_000}

  def test_is_returned_from_the_account_that_holds_it_when_the_user_asks(self) -> None:
    (proposal,) = ateforing(fond("2110", None, 50_000), rate="0.02", on_2110=20_000)["proposals"]
    assert (proposal["label"], proposal["amount"], proposal["required"]) == ("Återföring periodiseringsfond konto 2110", 20_000, False)
    debit, credit = proposal["lines"]
    assert (debit["account_number"], debit["debit_amount"]) == ("2110", 20_000)
    assert (credit["account_number"], credit["credit_amount"]) == ("8819", 20_000)


def line(account: str, day: str, credit: Any = 0, debit: Any = 0, entry: str = "je") -> Row:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, "journal_entry_id": entry, "journal_entries": {"entry_date": day}}


type PlantLines = Callable[..., list[Row]]


@pytest.fixture
def plant_lines(monkeypatch: pytest.MonkeyPatch) -> PlantLines:
  """Plant the entry lines read (or the error raised); returns the reads' options."""

  def plant(*lines: Row, error: Exception | None = None) -> list[Row]:
    reads: list[Row] = []

    async def fetch(_session: Any, **options: Any) -> list[Row]:
      reads.append(options)
      if error:
        raise error
      return list(lines)

    monkeypatch.setattr(periodiseringsfond, "fetch_entry_lines", fetch)
    return reads

  return plant


async def fonder_at(closing: str, start: str, opening_balance_entry_id: str | None = None) -> list[Row]:
  session: Any = None
  return await list_existing_periodiseringsfonder(session, UUID(int=1), closing, start, opening_balance_entry_id)


@pytest.mark.asyncio
class TestListExistingPeriodiseringsfonder:
  async def test_reads_the_lines_once_with_their_entry_dates(self, plant_lines: PlantLines) -> None:
    reads = plant_lines()
    assert await fonder_at("2025-12-31", "2025-01-01") == []
    (options,) = reads
    assert (options["entry_columns"], options["line_columns"]) == ("id, entry_date", "account_number, debit_amount, credit_amount")

  async def test_scopes_the_read_to_the_company_the_closing_date_and_the_fond_accounts(self, session: AsyncSession) -> None:
    seed, other = await seed_company(session), await seed_company(session)
    next_year = await insert_fiscal_period(session, seed.user_id, seed.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31))

    async def book(at: Seeded, number: int, amount: int, *, account: str = "2126", day: date = date(2026, 12, 31), reverses: UUID | None = None) -> UUID:
      debit, credit = ("8811", account) if amount > 0 else (account, "8811")
      lines = [Line(debit, debit_amount=abs(amount)), Line(credit, credit_amount=abs(amount))]
      return await insert_posted_journal_entry(session, at, voucher_number=number, lines=lines, entry_date=day, reverses_id=reverses)

    await book(seed, 1, 60_000)
    # A reversed original and its storno cancel: a posted-only read would show the storno's debit as a phantom negative balance.
    original = await book(seed, 2, 25_000)
    storno = await book(seed, 3, -25_000, reverses=original)
    await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id"), {"s": storno, "id": original})
    await book(Seeded(seed.user_id, seed.company_id, next_year), 1, 9_000, day=date(2027, 1, 1))
    await book(other, 1, 7_000)
    await book(seed, 4, 5_000, account="2099")

    found = await list_existing_periodiseringsfonder(session, seed.company_id, "2026-12-31", "2026-01-01")
    assert found == [fond("2126", 2026, 60_000, 0)]

  async def test_sums_per_account_balances_and_splits_opening_from_closing(self, plant_lines: PlantLines) -> None:
    plant_lines(
      line("2125", "2026-12-31", credit=100_000),
      line("2125", "2026-12-31", debit=20_000),
      # Numeric strings and nulls coerce.
      line("2120", "2020-12-31", credit="50000", debit=None),
      # 2129 is the 2019 collision account per the BAS 2020 seed.
      line("2129", "2019-12-31", credit=10_000),
      # 2150 (ackumulerade överavskrivningar) is no periodiseringsfond.
      line("2150", "2020-12-31", credit=5_000),
    )
    assert await fonder_at("2026-12-31", "2026-01-01") == [
      fond("2129", 2019, 10_000, must_return=True),
      fond("2120", 2020, 50_000, must_return=True),
      fond("2125", 2025, 80_000, 0),
    ]

  async def test_keeps_a_fond_booked_on_211x_or_213x(self, plant_lines: PlantLines) -> None:
    plant_lines(
      line("2110", "2022-12-31", credit=200_000),
      line("2130", "2020-12-31", credit=30_000),
      line("2135", "2025-12-31", credit=40_000),
      line("2124", "2024-12-31", credit=60_000),
      line("2150", "2024-12-31", credit=70_000),
      line("2140", "2024-12-31", credit=9_000),
    )
    # Oldest cohort first, the fond without a cohort year last.
    assert await fonder_at("2026-12-31", "2026-01-01") == [
      fond("2130", 2020, 30_000, must_return=True),
      fond("2124", 2024, 60_000),
      fond("2135", 2025, 40_000),
      fond("2110", None, 200_000),
    ]

  async def test_puts_the_opening_balance_of_211x_and_213x_fonder_in_the_schablonintakt_base(self, plant_lines: PlantLines) -> None:
    plant_lines(line("2110", "2022-12-31", credit=200_000), line("2133", "2023-12-31", credit=100_000), line("2124", "2024-12-31", credit=100_000))
    fonder = await fonder_at("2025-12-31", "2025-01-01")
    result = propose_ateforing(fonder, {"schablonintakt_rate": resolve_schablonintakt_rate(2025, fonder)})
    # 400 000 kr at 1,96 % = 7 840 kr, Skatteverket's own example amount.
    assert result == {"proposals": [], "schablonintaktAmount": 7_840}

  async def test_consults_the_slr_table_when_the_only_opening_fond_is_on_2110(self, plant_lines: PlantLines) -> None:
    plant_lines(line("2110", "2022-12-31", credit=200_000))
    assert resolve_schablonintakt_rate(2025, await fonder_at("2025-12-31", "2025-01-01")) == D("0.0196")

  async def test_does_not_double_count_a_fond_carried_via_an_opening_balance_entry(self, plant_lines: PlantLines) -> None:
    opening_entry = str(uuid4())
    plant_lines(
      line("2124", "2024-12-31", credit=60_000, entry="prior"),
      line("2124", "2025-01-01", credit=60_000, entry=opening_entry),
      line("2124", "2025-12-31", debit=10_000, entry="current"),
    )
    assert await fonder_at("2025-12-31", "2025-01-01", opening_entry) == [fond("2124", 2024, 50_000, 60_000)]

  async def test_keeps_a_fond_fully_returned_during_the_period(self, plant_lines: PlantLines) -> None:
    plant_lines(line("2121", "2021-12-31", credit=40_000), line("2121", "2026-12-31", debit=40_000))
    assert await fonder_at("2026-12-31", "2026-01-01") == [fond("2121", 2021, 0, 40_000)]

  async def test_drops_near_zero_balances(self, plant_lines: PlantLines) -> None:
    plant_lines(line("2123", "2023-12-31", credit=D("1000.004"), debit=1_000), line("2124", "2024-12-31", credit=30_000))
    assert [found["account_number"] for found in await fonder_at("2026-12-31", "2026-01-01")] == ["2124"]

  async def test_wraps_read_failures_in_the_periodiseringsfond_error(self, plant_lines: PlantLines) -> None:
    plant_lines(error=RuntimeError("boom"))
    with pytest.raises(RuntimeError, match="Failed to fetch periodiseringsfond balances: boom"):
      await fonder_at("2025-12-31", "2025-01-01")

  @pytest.mark.parametrize(
    ("closing", "start", "message"),
    [
      ("not-a-date", "2025-01-01", "Invalid closing date: not-a-date"),
      ("2025-12-31", "not-a-date", "Invalid period start: not-a-date"),
      ("2025-12-31", "2025-02-31", "Invalid period start: 2025-02-31"),
    ],
  )
  async def test_rejects_an_impossible_date_before_querying(self, plant_lines: PlantLines, closing: str, start: str, message: str) -> None:
    reads = plant_lines()
    with pytest.raises(ValueError, match=message):
      await fonder_at(closing, start)
    assert reads == []
