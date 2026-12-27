"""Golden parity of a nedskrivning or its reversal, the split at the transition to K3, the fond för utvecklingsutgifter and the
bostadsrättsförening's chapter 38 facts, refusals included (recorded by
docs/port/tools/parity/record_closing_api11_adjustments.py)."""

import asyncio
from collections import Counter
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.annual_report.brf.chapter_38_disclosures import BRF_DISCLOSURE_REQUIREMENTS, build_brf_forvaltningsberattelse_facts
from api.annual_report.brf.key_ratios import build_brf_key_ratio_table, ledger_facts_for_key_ratios
from api.bookkeeping.service import AssetValueAdjustmentBlockedError
from api.closing import development_fund, repository
from api.closing.asset_component_history import ComponentSplit
from api.closing.asset_transition_split_rows import TransitionSplitFigures, transition_split_rows
from api.closing.asset_value_adjustment_plan import build_value_adjustment_plan
from api.closing.repository import PeriodRow
from api.reports import service as reports
from api.tests.parity.closing.test_parity_closing_api02 import _snake
from api.tests.parity.closing.test_parity_closing_api03_assets import _check

type Row = dict[str, Any]


def test_the_value_adjustment_plan() -> None:
  def plan(given: Row) -> Row:
    posted = {row["id"] for row in given["schedules"] if row["journal_entry_id"]}
    splits = [ComponentSplit(row["schedule_id"], row["component_id"], Decimal(row["amount"])) for row in given.pop("splits") if row["schedule_id"] in posted]
    try:
      planned = build_value_adjustment_plan(input_=given.pop("input"), splits=splits, **given)
    except AssetValueAdjustmentBlockedError as error:
      return {"refused": error.reason}
    except RuntimeError as error:
      return {"refused": str(error)}
    del planned["asset"]
    return planned

  results = _check("value_adjustment_plan", plan)
  assert set(Counter(result["refused"] for result in results if "refused" in result)) >= {
    "period_locked",
    "before_acquisition",
    "goodwill_reversal",
    "later_depreciation_posted",
    "later_adjustment",
    "year_not_depreciated",
    "history_incomplete",
    "no_write_down",
    "nothing_to_reverse",
    "Fiscal period not found",
  }
  plans = [result for result in results if "lines" in result]
  assert all(sum(result["kind"] == kind for result in plans) > 100 for kind in ("impairment", "impairment_reversal"))
  spread = [result for result in plans if len(result.get("components") or ()) > 1]
  assert len(spread) > 50
  assert all(sum(line["amount"] for line in result["components"]) == result["amount"] for result in spread)


def test_the_transition_split() -> None:
  def split(figures: Row, components: list[Row]) -> Row:
    rows, errors = transition_split_rows(TransitionSplitFigures(**figures), components)
    return {"rows": rows, "errors": errors}

  results = _check("transition_split", split)
  assert sum(bool(result["rows"]) for result in results) > 200
  assert sum(bool(result["errors"]) for result in results) > 200


def test_the_development_fund(monkeypatch: pytest.MonkeyPatch) -> None:
  case: Row = {}

  async def framework(*_: Any) -> Any:
    return case["framework"]

  async def trial_balance(*_: Any, closing_entry: str) -> Row:
    assert closing_entry == "include"
    return {"rows": case["trial_balance"]}

  async def period(*_: Any) -> PeriodRow:
    return PeriodRow(**case["period"])

  async def assets(*_: Any) -> list[Row]:
    return case["assets"]

  async def policy(*_: Any) -> tuple[str, str | None]:
    return "k3", case["model"]

  async def due(*_: Any) -> Row:
    return {"items": [{"asset": item["asset"], "existingJournalEntryId": item["existing_journal_entry_id"]} for item in case["due"]]}

  async def carrying(_: Any, __: Any, held: list[Row], day: str) -> dict[str, Decimal]:
    return {asset["id"]: Decimal(case["carrying"][day][asset["id"]]) for asset in held}

  monkeypatch.setattr(development_fund, "resolve_accounting_framework", framework)
  monkeypatch.setattr(reports, "generate_trial_balance", trial_balance)
  monkeypatch.setattr(repository, "fiscal_period_or_raise", period)
  monkeypatch.setattr(repository, "development_policy", policy)
  monkeypatch.setattr(development_fund, "list_assets", assets)
  monkeypatch.setattr(development_fund, "propose_annual_postings", due)
  monkeypatch.setattr(development_fund, "load_carrying_amounts_at", carrying)

  def built(given: Row) -> Any:
    nonlocal case
    case = given
    return _snake(asyncio.run(development_fund.build_development_fund_proposal(None, UUID(int=0), str(UUID(int=1)), given["form"])))  # type: ignore[arg-type]

  results = _check("development_fund", built)
  answers = [result for result in results if result]
  assert len(answers) < len(results)
  proposals = [result["proposal"] for result in answers if result["proposal"]]
  assert sum(proposal["signed_amount"] > 0 for proposal in proposals) > 50
  assert sum(proposal["signed_amount"] < 0 for proposal in proposals) > 50
  warnings = " ".join(result["warning"] or "" for result in answers)
  assert all(
    words in warnings
    for words in (
      "inte är markerade",
      "anläggningsregistret förklarar",
      "inget eget utvecklingsarbete",
      "aktiveringsmodellen",
      "avskrivningar på",
      "större än",
      "har redan bokförts",
    )
  )


def test_the_brf_key_ratios() -> None:
  results = _check(
    "brf_key_ratios",
    lambda years, rows, mapping: {"table": build_brf_key_ratio_table(years), "ledger": ledger_facts_for_key_ratios(rows, mapping)},
  )
  assert sum(len(result["table"]["years"]) == 4 for result in results) > 50


def test_the_brf_facts() -> None:
  def facts(stated: Row, context: Row) -> Row:
    built = build_brf_forvaltningsberattelse_facts(stated, {"years": [], "issues": []}, context)  # type: ignore[arg-type]
    requirements = [requirement._asdict() for requirement in BRF_DISCLOSURE_REQUIREMENTS]
    return {"energy_exclusions": built.energy_exclusions, "issues": built.issues, "requirements": requirements}

  results = _check("brf_facts", facts)
  assert len({issue["code"] for result in results for issue in result["issues"]}) == 10
