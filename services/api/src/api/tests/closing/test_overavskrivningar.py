"""Ports of src/lib/bokslut/__tests__/overavskrivningar-service.test.ts (12 cases) and overavskrivningar-calculator.test.ts (11):
the calculator over planted books, then once over a company in Postgres with only the trial balance planted."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest
from api.closing import depreciation_postings, overavskrivningar, repository, tax_depreciation_election
from api.closing import service as closing
from api.closing.overavskrivningar import calculate_overavskrivningar, propose_overavskrivningar
from api.closing.tax_depreciation import compute_tax_depreciation
from api.reports import service as reports
from api.tests.assets.pg_assets import commit_depreciation, insert_asset, insert_depreciation_draft, insert_unposted_schedule
from api.tests.closing.dispositions_books import Planted
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type Row = dict[str, Any]


class TestTheTaxDepreciationRules:
  """The old second copy's assertions, kept against compute_tax_depreciation."""

  @staticmethod
  def closing(opening: int, additions: int, disposals: int, months: int = 12, cohorts: Sequence[tuple[int, int]] = ()) -> tuple[Any, Any, Any]:
    result = compute_tax_depreciation(
      method="rakenskapsenlig",
      selected_rule="huvudregel_30",
      opening_tax_value=opening,
      additions=additions,
      disposals=disposals,
      period_months=months,
      cohorts=[{"label": f"c{elapsed}", "acquisitionCost": Decimal(cost), "elapsedMonths": elapsed} for cost, elapsed in cohorts],
    )
    rule30, rule20 = (alternative["closingTaxValue"] for alternative in result["alternatives"])
    return result["basis"], rule30, rule20

  def test_30_leaves_70_percent_of_opening_value_plus_additions_less_disposals(self) -> None:
    assert self.closing(100_000, 50_000, 20_000)[:2] == (130_000, 91_000)

  def test_30_pro_rates_the_rate_for_a_six_month_period(self) -> None:
    assert self.closing(100_000, 0, 0, 6)[1] == 85_000

  def test_30_never_produces_a_negative_basis(self) -> None:
    assert self.closing(10_000, 0, 20_000)[:2] == (0, 0)

  def test_20_leaves_a_fifth_less_per_year_of_age(self) -> None:
    # 80 + 60 + 40 + 20 + 0
    assert self.closing(400_000, 100_000, 0, cohorts=[(100_000, months) for months in (12, 24, 36, 48, 60)])[2] == 200_000

  def test_20_pro_rates_shortened_fiscal_periods(self) -> None:
    # Current cohort: 6 months (10 %). Prior: 6 + 12 months (30 %).
    assert self.closing(100_000, 100_000, 0, 6, [(100_000, 6), (100_000, 18)])[2] == 160_000


def booked(result: Row) -> list[tuple[Any, Any, Any]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in result["lines"]]


class TestProposeOveravskrivningar:
  def test_emits_a_balanced_8853_2153_entry_for_a_positive_amount(self) -> None:
    result = propose_overavskrivningar({"additionalAmount": 25_000})
    assert result is not None
    assert booked(result) == [("8853", 25_000, 0), ("2153", 0, 25_000)]
    assert (result["amount"], result["signedAmount"], result["warnings"]) == (25_000, 25_000, [])

  def test_emits_a_reversal_for_a_negative_amount_with_a_warning(self) -> None:
    result = propose_overavskrivningar({"additionalAmount": -10_000})
    assert result is not None
    assert booked(result) == [("2153", 10_000, 0), ("8853", 0, 10_000)]
    assert (result["amount"], result["signedAmount"], result["required"], len(result["warnings"])) == (10_000, -10_000, True, 1)

  def test_returns_none_for_a_zero_amount(self) -> None:
    assert propose_overavskrivningar({"additionalAmount": 0}) is None

  def test_rounds_fractional_input_to_ore(self) -> None:
    result = propose_overavskrivningar({"additionalAmount": Decimal("1234.567")})
    amount = Decimal("1234.57")
    assert result is not None
    assert (result["amount"], booked(result)) == (amount, [("8853", amount, 0), ("2153", 0, amount)])

  @pytest.mark.parametrize(("category", "accounts", "label"), [("building", ["8852", "2152"], "byggnader"), ("immaterial", ["8851", "2151"], "immateriella")])
  def test_uses_the_accounts_of_the_category(self, category: str, accounts: list[str], label: str) -> None:
    result = propose_overavskrivningar({"additionalAmount": 50_000, "category": category})
    assert result is not None
    assert [line["account_number"] for line in result["lines"]] == accounts
    assert label in result["label"]

  def test_defaults_to_maskiner_och_inventarier(self) -> None:
    result = propose_overavskrivningar({"additionalAmount": 20_000})
    assert result is not None
    assert [line["account_number"] for line in result["lines"]] == ["8853", "2153"]


PERIOD = {"id": "period-2026", "period_start": "2026-01-01", "period_end": "2026-12-31"}


def asset(**overrides: Any) -> Row:
  return {
    "id": "asset-1",
    "category": "equipment",
    "acquisition_date": "2026-01-15",
    "acquisition_cost": Decimal(100_000),
    "depreciation_method": "linear",
    "bas_asset_account": "1220",
    "bas_accumulated_account": "1229",
    "disposed_at": None,
    "disposed_proceeds": None,
    "disposed_proceeds_vat": Decimal(0),
    **overrides,
  }


def row(account: str, **values: int) -> Row:
  sides = {f"{when}_{side}": Decimal(0) for when in ("opening", "period", "closing") for side in ("debit", "credit")}
  return {"account_number": account, **sides, **{name: Decimal(value) for name, value in values.items()}}


DEPRECIATED = [row("1220", period_debit=100_000, closing_debit=100_000), row("1229", period_credit=20_000, closing_credit=20_000)]


def election(method: str = "rakenskapsenlig", rule: str | None = "huvudregel_30", *, stale: bool = False) -> Row:
  return {"status": "ready", "isStale": stale, "snapshot": {"method": method, "selectedRule": rule, "closingTaxValue": Decimal(75_000)}}


@pytest.fixture
def books(monkeypatch: pytest.MonkeyPatch) -> Planted:
  """One machine bought in the year, its planenliga avskrivning posted, and no saved election."""
  planted = Planted(monkeypatch)
  planted.plant(overavskrivningar, "list_assets", [asset()])
  planted.plant(reports, "generate_trial_balance", {"rows": DEPRECIATED})
  planted.plant(depreciation_postings, "propose_annual_postings", {"items": [{"asset": asset(), "existingJournalEntryId": "entry-1"}]})
  planted.plant(tax_depreciation_election, "load_tax_depreciation_view", {"status": "needs_method", "snapshot": None, "isStale": False})
  planted.plant(repository, "fiscal_period_spans", [PERIOD])
  return planted


async def calculate(entity_type: str = "aktiebolag") -> Row:
  return await calculate_overavskrivningar({"session": None, "company_id": None, "fiscal_period": PERIOD, "entity_type": entity_type})


@pytest.mark.asyncio
class TestCalculateOveravskrivningar:
  async def test_proposes_the_8853_2153_bridge_after_planned_depreciation_is_posted(self, books: Planted) -> None:
    result = await calculate()
    # The 30-rule's residual 70 000 beats the 20-rule's 80 000; book value is 80 000, so 10 000 is bridged through the reserve.
    assert (result["status"], result["selectedRule"], result["targetReserve"], result["proposal"]["signedAmount"]) == ("ready", "30-regeln", 10_000, 10_000)
    assert [line["account_number"] for line in result["proposal"]["lines"]] == ["8853", "2153"]

  async def test_bridges_book_value_to_the_elected_closing_tax_value(self, books: Planted) -> None:
    books.answers["load_tax_depreciation_view"] = election()
    result = await calculate()
    assert (result["status"], result["targetReserve"], result["proposal"]["signedAmount"]) == ("ready", 5_000, 5_000)

  async def test_blocks_when_the_election_is_restvardeavskrivning(self, books: Planted) -> None:
    books.answers["load_tax_depreciation_view"] = election("restvarde", None)
    result = await calculate()
    assert result["status"] == "blocked"
    assert "restvärdeavskrivning" in result["warning"]

  async def test_blocks_when_the_saved_election_no_longer_matches_its_basis(self, books: Planted) -> None:
    books.answers["load_tax_depreciation_view"] = election(stale=True)
    result = await calculate()
    assert result["status"] == "blocked"
    assert "Spara om valet" in result["warning"]

  async def test_applies_to_an_ekonomisk_forening_exactly_as_to_an_ab(self, books: Planted) -> None:
    result = await calculate("ekonomisk_forening")
    assert (result["status"], result["targetReserve"]) == ("ready", 10_000)

  @pytest.mark.parametrize("entity_type", ["enskild_firma", "ideell_forening", "handelsbolag"])
  async def test_is_not_applicable_to_forms_without_corporate_tax_dispositions(self, books: Planted, entity_type: str) -> None:
    assert (await calculate(entity_type))["status"] == "not_applicable"
    # Nor are the assets or the ledger read (the TS's last case, for a sole trader).
    assert books.calls == {}

  async def test_requires_a_release_when_the_reserve_exceeds_the_lawful_target(self, books: Planted) -> None:
    books.answers["list_assets"] = [asset(acquisition_date="2020-01-01")]
    books.answers["generate_trial_balance"] = {
      "rows": [
        row("1220", opening_debit=100_000, closing_debit=100_000),
        row("1229", opening_credit=60_000, closing_credit=80_000),
        row("2153", opening_credit=30_000, closing_credit=30_000),
      ]
    }
    result = await calculate()
    assert (result["targetReserve"], result["proposal"]["signedAmount"], result["proposal"]["required"]) == (20_000, -10_000, True)
    assert [line["account_number"] for line in result["proposal"]["lines"]] == ["2153", "8853"]

  async def test_fails_closed_when_the_asset_register_does_not_reconcile_to_12xx(self, books: Planted) -> None:
    books.answers["generate_trial_balance"] = {"rows": [row("1220", closing_debit=90_000), row("1229", closing_credit=20_000)]}
    result = await calculate()
    assert (result["status"], result["proposal"]) == ("blocked", None)
    assert "stämmer inte" in result["warning"]
    assert "propose_annual_postings" not in books.calls

  async def test_waits_until_current_period_planned_depreciation_is_posted(self, books: Planted) -> None:
    books.answers["propose_annual_postings"] = {"items": [{"asset": asset(), "existingJournalEntryId": None}]}
    books.answers["generate_trial_balance"] = {"rows": [row("1220", closing_debit=100_000)]}
    result = await calculate()
    assert result["status"] == "blocked"
    assert "planenliga avskrivningarna först" in result["warning"]

  async def test_does_not_propose_a_second_optional_increase_after_one_was_posted_this_period(self, books: Planted) -> None:
    books.answers["generate_trial_balance"] = {"rows": [*DEPRECIATED, row("2153", period_credit=5_000, closing_credit=5_000)]}
    result = await calculate()
    assert (result["maximumSignedChange"], result["currentPeriodChange"], result["proposal"]) == (5_000, 5_000, None)


@pytest.mark.asyncio
async def test_reads_the_register_the_posted_depreciation_and_the_saved_election(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  seed = await seed_company(session)
  Planted(monkeypatch).plant(reports, "generate_trial_balance", {"rows": DEPRECIATED})
  machine = await insert_asset(session, seed)
  period_id = str(seed.fiscal_period_id)
  # The form is read from the company: no entity_type.
  input_ = {"session": session, "company_id": seed.company_id, "fiscal_period": {**PERIOD, "id": period_id}}
  assert "planenliga avskrivningarna först" in (await calculate_overavskrivningar(input_))["warning"]

  await insert_unposted_schedule(session, seed, machine)
  await commit_depreciation(session, seed, machine, await insert_depreciation_draft(session, seed))
  unelected = await calculate_overavskrivningar(input_)
  assert (unelected["targetReserve"], unelected["proposal"]["computation"]["elected"]) == (10_000, False)

  await closing.save_tax_depreciation_election(
    session,
    seed.company_id,
    seed.user_id,
    period_id,
    {
      "method": "rakenskapsenlig",
      "selected_rule": "huvudregel_30",
      "opening_tax_value": Decimal(0),
      "elected_deduction": Decimal(25_000),
      "book_conformity_confirmed": True,
    },
  )
  elected = await calculate_overavskrivningar(input_)
  assert (elected["targetReserve"], elected["proposal"]["computation"]["taxResidual"]) == (5_000, 75_000)


@pytest.mark.asyncio
async def test_a_failed_settings_read_raises_instead_of_falling_back_to_the_company_form(session: AsyncSession) -> None:
  seed = await seed_company(session)
  await session.execute(text("ALTER TABLE company_settings RENAME COLUMN entity_type TO entity_type_gone"))
  input_ = {"session": session, "company_id": seed.company_id, "fiscal_period": {**PERIOD, "id": str(seed.fiscal_period_id)}}
  with pytest.raises(RuntimeError, match=r"^Failed to load company entity type: column company_settings\.entity_type does not exist$"):
    await calculate_overavskrivningar(input_)
