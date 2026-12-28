"""The asset register's pure rules: ports of src/lib/bokslut/assets/__tests__/k2-account-guard.test.ts (28 cases),
k3-accounts-in-bas.test.ts (1), the validateComponents cases of k3-components.test.ts (15) and the note and validation
cases of opening-depreciation.test.ts (7). Golden parity: tests/parity/assets/rules."""

from decimal import Decimal
from typing import Any

import pytest
from api.accounts.bas_reference import BAS_REFERENCE, get_bas_reference, is_standard_bas_account
from api.annual_report.asset_note_figures import PeriodLike, PostedScheduleRow, compute_asset_note_figures
from api.closing.asset_k2_account_guard import find_k2_excluded_account, k2_excluded_account_messages
from api.closing.asset_k3_components import validate_components
from api.closing.asset_opening_depreciation import validate_opening_depreciation
from api.closing.asset_register import DEFAULT_ACCOUNTS_BY_CATEGORY, OWN_DEVELOPMENT_ACCOUNTS

EGENUPPARBETADE = ["1010", "1011", "1012", "1018", "1019", "1081"]
EJ_K2 = [account for account in BAS_REFERENCE if account["k2_excluded"]]
ENTITY_TYPES = ("aktiebolag", "enskild_firma", None)


def messages(number: str, entity_type: str | None = "aktiebolag") -> tuple[str, str]:
  account = get_bas_reference(number)
  assert account is not None
  found = k2_excluded_account_messages(account, entity_type)
  return found["message_sv"], found["message_en"]


class TestFindK2ExcludedAccount:
  def found(self, *numbers: str | None) -> str | None:
    account = find_k2_excluded_account(numbers)
    return account["account_number"] if account else None

  def test_returns_the_first_ej_k2_account(self) -> None:
    assert (self.found("1030", "1010"), self.found("1010", "1370")) == ("1010", "1010")

  def test_is_none_when_every_account_is_allowed(self) -> None:
    assert (self.found("1030", "1039"), self.found(None, "1220", "1229")) == (None, None)

  def test_an_unknown_number_is_allowed(self) -> None:
    assert self.found("9999") is None


class TestK2ExcludedAccountMessages:
  def test_the_chart_marks_exactly_the_egenupparbetade_accounts(self) -> None:
    intangible = [a["account_number"] for a in EJ_K2 if a["account_class"] == 1 and a["account_group"] == "10"]
    assert intangible == EGENUPPARBETADE

  @pytest.mark.parametrize("number", EGENUPPARBETADE)
  def test_cites_punkt_10_4_for_an_egenupparbetad_account(self, number: str) -> None:
    sv, en = messages(number)
    assert all(part in sv for part in (number, "egenupparbetade utvecklingsutgifter", "BFNAR 2016:10 punkt 10.4"))
    assert all(part in en for part in ("internally generated development expenditure", "BFNAR 2016:10 paragraph 10.4"))

  @pytest.mark.parametrize("number", EGENUPPARBETADE)
  def test_points_at_the_account_for_an_acquired_intangible(self, number: str) -> None:
    sv, en = messages(number)
    assert "1090" in sv and "förvärvad immateriell tillgång" in sv
    assert "1090" in en and "acquired intangible asset" in en

  @pytest.mark.parametrize(
    "wrong",
    [
      pytest.param(("Byt regelverk", "Inställningar", "Switch the accounting framework", "Settings"), id="never tells the user to change the framework"),
      pytest.param(("företaget tillämpar", "ert företag", "the company applies", "your company"), id="never asserts which framework the company applies"),
    ],
  )
  def test_no_message_on_any_ej_k2_account(self, wrong: tuple[str, ...]) -> None:
    for account in EJ_K2:
      for entity_type in ENTITY_TYPES:
        text = " ".join(k2_excluded_account_messages(account, entity_type).values())
        assert [phrase for phrase in wrong if phrase in text] == [], account["account_number"]

  def test_never_cites_punkt_10_4_outside_kontogrupp_10(self) -> None:
    others = [account for account in EJ_K2 if account["account_number"] not in EGENUPPARBETADE]
    assert others
    for account in others:
      sv, en = messages(account["account_number"])
      assert all(part in sv for part in (account["account_number"], "Ej K2", "K3"))
      assert not any(part in sv for part in ("10.4", "egenupparbetade", "1090"))
      assert "Ej K2" in en
      assert not any(part in en for part in ("10.4", "intangible", "1090"))

  def test_names_the_account(self) -> None:
    assert "1370 (Uppskjuten skattefordran)" in messages("1370")[0]


class TestAnEnskildFirma:
  """It prepares no årsredovisning, so it gets neither the citation nor K3 as a way out."""

  @pytest.mark.parametrize("number", EGENUPPARBETADE)
  def test_drops_the_citation_but_keeps_the_remedy(self, number: str) -> None:
    sv, en = messages(number, "enskild_firma")
    assert all(part in sv for part in (number, "Ej K2", "anläggningsregistret", "1090"))
    assert not any(part in sv for part in ("BFNAR 2016:10", "10.4", "K3"))
    assert "1090" in en and "BFNAR 2016:10" not in en and "K3" not in en

  def test_drops_the_k3_line_for_the_other_accounts(self) -> None:
    sv, en = messages("1370", "enskild_firma")
    assert "1370 (Uppskjuten skattefordran)" in sv and "Ej K2" in sv
    assert not any(part in text for part in ("K3", "1090") for text in (sv, en))

  def test_an_unknown_entity_gets_the_same_neutral_wording(self) -> None:
    assert messages("1010", None) == messages("1010", "enskild_firma")


def test_every_account_the_k3_asset_paths_write_is_a_standard_bas_account() -> None:
  """An account the company's chart lacks is added from the BAS reference, so each must be in it (crm#1452)."""
  impairment = ["7710", "7760", "7720", "7770", "7731", "7781", "7732", "7782", "7733", "7783", "1098", "1118", "1158", "1218", "1228", "1298"]
  # Mark, uppskjuten skatt, and own development with its fund.
  others = ["1130", "7820", "2240", "1370", "8940", *OWN_DEVELOPMENT_ACCOUNTS.values(), "2089"]
  defaults = [account for triple in DEFAULT_ACCOUNTS_BY_CATEGORY.values() for account in triple.values()]
  assert [account for account in (*impairment, *others, *defaults) if not is_standard_bas_account(account)] == []


def component(name: str, cost: Any, life: Any = 60, **more: Any) -> dict[str, Any]:
  return {"name": name, "cost": cost, "useful_life_months": life, **more}


class TestValidateComponents:
  def errors(self, components: Any, cost: int = 100_000, **asset: Any) -> list[str]:
    return validate_components({"acquisition_cost": cost, "k3_components": components, **asset})["errors"]

  def test_no_components_are_no_errors(self) -> None:
    assert self.errors(None) == []

  def test_nor_is_a_missing_key(self) -> None:
    assert validate_components({"acquisition_cost": 100_000})["errors"] == []

  def test_a_breakdown_that_sums_to_the_cost(self) -> None:
    parts = [component("Stomme", 600_000, 600), component("Tak", 300_000, 360), component("Installationer", 100_000, 240)]
    assert self.errors(parts, 1_000_000) == []

  @pytest.mark.parametrize("second", [45_000, Decimal("49999.5")])
  def test_a_breakdown_that_does_not(self, second: Any) -> None:
    assert any("summerar" in error for error in self.errors([component("A", 50_000), component("B", second)]))

  def test_mark_is_not_depreciated_and_takes_no_opening(self) -> None:
    assert self.errors([component("Byggnad", 700_000, 600), component("Mark", 300_000, None)], 1_000_000) == []
    opened = component("Mark", 300_000, None, opening_accumulated_depreciation=1_000, opening_depreciation_date="2025-12-31")
    assert any("skrivs av" in error for error in self.errors([opened], 300_000))

  def test_an_opening_is_within_the_base_dated_and_not_before_the_acquisition(self) -> None:
    errors = self.errors(
      [
        component("A", 50_000, opening_accumulated_depreciation=60_000, opening_depreciation_date="2025-12-31"),
        component("B", 50_000, opening_accumulated_depreciation=1_000),
        component("C", Decimal("0.5"), acquisition_date="2024-01-01"),
      ],
      acquisition_date="2025-01-01",
    )
    for name, words in (("A", "överstiga"), ("B", "datumet"), ("C", "före tillgången")):
      assert any(error.startswith(f"{name}:") and words in error for error in errors), name

  @pytest.mark.parametrize(
    ("components", "words"),
    [
      pytest.param([component("A", 50_000, -60), component("B", 50_000)], "nyttjandeperioden", id="negative life"),
      pytest.param([component("A", 100_000, 60.5)], "heltal", id="life in part months"),
      pytest.param([component("A", 0), component("B", 100_000)], "anskaffningsvärdet", id="no cost"),
      pytest.param([component("A", 50_000, salvage_value=60_000), component("B", 50_000)], "restvärdet", id="salvage above cost"),
      pytest.param([component("A", 100_000, salvage_value=-100)], "restvärdet", id="negative salvage"),
      pytest.param([], "tom", id="an empty list"),
    ],
  )
  def test_refuses(self, components: list[dict[str, Any]], words: str) -> None:
    assert any(words in error.lower() for error in self.errors(components))

  def test_refuses_what_is_no_list(self) -> None:
    assert self.errors("not-an-array")

  def test_reports_every_error(self) -> None:
    assert len(self.errors([component("A", -100, 0), component("B", 50_000, salvage_value=60_000)])) >= 3


OPENING = {"opening_accumulated_depreciation": Decimal(60_000), "opening_depreciation_date": "2024-12-31"}
OPENED_ASSET = {
  "id": "asset-1",
  "name": "Maskin",
  "category": "equipment",
  "acquisition_date": "2022-01-01",
  "acquisition_cost": Decimal(100_000),
  "salvage_value": Decimal(0),
  "useful_life_months": 60,
  "bas_asset_account": "1220",
  "bas_accumulated_account": "1229",
  "bas_expense_account": "7832",
  "disposed_at": None,
  "k3_components": None,
  **OPENING,
}


class TestAssetNoteFiguresWithAnOpeningBalance:
  def figures(self, current: int, schedules: list[PostedScheduleRow]) -> tuple[Decimal, Decimal, Decimal]:
    periods = [PeriodLike(f"p{y}", f"{y}-01-01", f"{y}-12-31") for y in range(2025, current + 1)]
    found = compute_asset_note_figures(assets=[OPENED_ASSET], posted_schedules=schedules, fiscal_periods=periods, current_period_id=f"p{current}")
    figures = found["asset-1"]
    return figures.ib_ack, figures.arets_avskrivning, figures.avgaende_ack

  def test_the_opening_is_in_the_ingaende_ackumulerade_avskrivningar(self) -> None:
    assert self.figures(2025, []) == (60_000, 20_000, 0)

  def test_what_is_posted_here_adds_to_it(self) -> None:
    schedule = PostedScheduleRow("asset-1", "p2025", Decimal(20_000), "je-1")
    assert self.figures(2026, [schedule]) == (80_000, 20_000, 0)


class TestValidateOpeningDepreciation:
  TODAY = "2026-09-22"

  def kinds(self, amount: Any = 0, dated: str | None = None, **asset: Any) -> list[str]:
    value = {"acquisition_cost": 100_000, "acquisition_date": "2022-01-01", "opening_accumulated_depreciation": amount, "opening_depreciation_date": dated}
    return [issue["kind"] for issue in validate_opening_depreciation({**value, **asset}, self.TODAY)]

  def test_accepts_no_opening_a_valid_pair_and_the_whole_cost(self) -> None:
    assert (self.kinds(), self.kinds(60_000, "2024-12-31"), self.kinds(100_000, self.TODAY)) == ([], [], [])

  def test_refuses_a_negative_amount_and_one_above_the_cost(self) -> None:
    assert self.kinds(Decimal("-0.01"), "2024-12-31") == ["negative"]
    assert self.kinds(Decimal("100000.01"), "2024-12-31") == ["exceeds_cost"]

  def test_caps_the_amount_at_the_cost_less_the_salvage_value(self) -> None:
    assert self.kinds(90_000, "2024-12-31", salvage_value=10_000) == []
    assert self.kinds(Decimal("90000.01"), "2024-12-31", salvage_value=10_000) == ["exceeds_cost"]

  def test_requires_a_date_from_the_acquisition_to_today(self) -> None:
    assert self.kinds(1_000) == ["date_required"]
    assert self.kinds(1_000, "2026-09-23") == ["date_future"]
    assert self.kinds(1_000, "2021-12-31") == ["date_before_acquisition"]

  def test_components_cap_it_at_their_depreciable_bases(self) -> None:
    components = [component("Stomme", 70_000, 600, salvage_value=10_000), component("Mark", 30_000, None)]
    assert self.kinds(60_000, "2024-12-31", k3_components=components) == []
    assert self.kinds(Decimal("60000.01"), "2024-12-31", k3_components=components) == ["exceeds_cost"]
