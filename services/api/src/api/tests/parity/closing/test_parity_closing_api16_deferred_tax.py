"""Golden parity of the uppskjuten skatt a K3 year proposes and of its movements for the note (recorded by
docs/port/tools/parity/record_closing_api16_deferred_tax.py)."""

import asyncio
from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest
from api.closing import deferred_tax
from api.closing import deferred_tax_repository as repository
from api.closing.asset_building_tax import BuildingTemporaryDifference
from api.reports import service as reports
from api.tests.parity.closing.test_parity_closing_api02 import _snake
from api.tests.parity.closing.test_parity_closing_api03_assets import _check

type Row = dict[str, Any]

COMPANY = UUID(int=0)
YEAR = str(UUID(int=2026))


def _plant(monkeypatch: pytest.MonkeyPatch, case: Row) -> None:
  """The year's reads find what `case` says."""

  def plant(module: Any, name: str, read: Callable[[], Any]) -> None:
    async def fake(*_: Any, **__: Any) -> Any:
      return read()

    monkeypatch.setattr(module, name, fake)

  def items() -> list[Row]:
    return [{**item, "fiscal_period_id": str(UUID(int=int(item["fiscal_period_id"].removeprefix("fp-"))))} for item in case["items"]]

  plant(deferred_tax, "resolve_accounting_framework", lambda: case["framework"])
  plant(reports, "generate_trial_balance", lambda: {"rows": case["trial_balance"]})
  plant(deferred_tax, "load_building_temporary_differences", lambda: [BuildingTemporaryDifference(**building) for building in case["buildings"]])
  plant(repository, "fiscal_period", lambda: {**case["period"], "id": YEAR})
  plant(repository, "assessment", lambda: case["assessment"])
  plant(repository, "posted_items", items)


def test_the_proposal(monkeypatch: pytest.MonkeyPatch) -> None:
  def built(given: Row) -> Any:
    _plant(monkeypatch, given)
    options = {"closingDeficit": given["closing_deficit"]}
    return _snake(asyncio.run(deferred_tax.build_deferred_tax_proposal(None, COMPANY, YEAR, options)))  # type: ignore[arg-type]

  results = _check("deferred_tax_proposal", built)
  answers = [result for result in results if result]
  assert 0 < len(results) - len(answers) < len(answers)
  proposals = [result["proposal"] for result in answers if result["proposal"]]
  assert len(proposals) > 500
  assert all(any(word in proposal["description"] for proposal in proposals) for word in ("ökar", "minskar"))
  assert sum(result["snapshot"]["needs_inputs"] for result in answers) > 100


def test_the_movements(monkeypatch: pytest.MonkeyPatch) -> None:
  def moved(given: Row) -> Any:
    _plant(monkeypatch, given)
    return _snake(asyncio.run(deferred_tax.deferred_tax_movements(None, COMPANY, YEAR)))  # type: ignore[arg-type]

  results = _check("deferred_tax_movements", moved)
  assert {row["kind"] for result in results for row in result["by_kind"]} == {"loss_carryforward", "building", "manual"}
