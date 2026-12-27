"""Golden parity of the skattemässiga avskrivning (its figures, the view, a preview and a saved election over registers and
chains of fiscal years) and of the bokslut checklist (recorded by docs/port/tools/parity/record_closing_api04_tax.py)."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.closing import repository, tax_depreciation_election
from api.closing.checklist import BOKSLUT_CHECKLIST, ChecklistReadiness, assemble_checklist, compute_auto_states
from api.closing.tax_depreciation import compute_tax_depreciation, fiscal_period_months
from api.tests.parity.closing.test_parity_closing_api02 import _snake
from api.tests.parity.closing.test_parity_closing_api03_assets import _check
from api.tests.parity.conftest import load_parity

type Row = dict[str, Any]


class _Session:
  @asynccontextmanager
  async def begin_nested(self) -> AsyncIterator[None]:
    yield


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Callable[..., Any]]:
  """The service over a case's tables, whose ids `fp-2026` become uuids."""
  tables: dict[str, list[Row]] = {}

  async def periods(*_: Any) -> list[Row]:
    return tables["fiscal_periods"]

  async def assets(*_: Any) -> list[Row]:
    return tables["assets"]

  async def save(_: Any, __: Any, period_id: UUID, values: Mapping[str, Any]) -> bool:
    (period,) = [row for row in tables["fiscal_periods"] if row["id"] == str(period_id)]
    if period["is_closed"] or period["locked_at"]:
      return False
    period.update(values)
    return True

  monkeypatch.setattr(repository, "tax_depreciation_periods", periods)
  monkeypatch.setattr(repository, "save_tax_depreciation", save)
  monkeypatch.setattr(tax_depreciation_election, "list_assets", assets)

  def _id(name: str | None) -> str | None:
    return name and str(UUID(int=int(name.removeprefix("fp-"))))

  def over(call: Callable[[Any, str, Row], Awaitable[Any]]) -> Callable[..., Any]:
    def port(register: dict[str, list[Row]], period_id: str, election: Row | None = None) -> Any:
      tables["assets"] = [_amounts(row) for row in register["assets"]]
      tables["fiscal_periods"] = [
        {**_amounts(row), "id": _id(row["id"]), "previous_period_id": _id(row["previous_period_id"])} for row in register["fiscal_periods"]
      ]
      shown = _snake(asyncio.run(call(_Session(), str(_id(period_id)), election or {})))  # type: ignore[arg-type]
      if shown["snapshot"] and "saved_at" in shown["snapshot"]["calculation"]:
        calculation = shown["snapshot"]["calculation"]
        del calculation["saved_at"]
        shown["snapshot"]["calculation"] = _decimals(calculation) | {"saved_by": "user-1"}
      return shown

    return port

  return over


def _amounts(row: Row) -> Row:
  return {key: Decimal(value) if isinstance(value, int) and not isinstance(value, bool) else value for key, value in row.items()}


def _decimals(value: Any) -> Any:
  """The stored calculation is JSON: its numbers as the recorder reads them."""
  if isinstance(value, Mapping):
    return {key: _decimals(item) for key, item in value.items()}
  if isinstance(value, list):
    return [_decimals(item) for item in value]
  return Decimal(repr(value)) if isinstance(value, float) else value


def test_the_figures() -> None:
  def figures(input_: Row) -> Any:
    names = ("label", "acquisitionCost", "elapsedMonths")
    cohorts: Any = [dict(zip(names, (cohort["label"], cohort["acquisition_cost"], cohort["elapsed_months"]), strict=True)) for cohort in input_["cohorts"]]
    return _snake(compute_tax_depreciation(**{**input_, "cohorts": cohorts}))

  results = _check("tax_depreciation", figures)
  assert sum(isinstance(result, dict) for result in results) > 2000


def test_the_months_of_a_period() -> None:
  _check("tax_period_months", fiscal_period_months)


def test_the_view(service: Callable[..., Callable[..., Any]]) -> None:
  results = _check("tax_view", service(lambda session, period, _: tax_depreciation_election.load_tax_depreciation_view(session, UUID(int=0), period)))
  assert len({result["status"] for result in results if isinstance(result, dict)}) == 5
  assert sum(isinstance(result, dict) and result["is_stale"] for result in results) > 100


def test_a_preview(service: Callable[..., Callable[..., Any]]) -> None:
  results = _check(
    "tax_preview",
    service(lambda session, period, election: tax_depreciation_election.preview_tax_depreciation_election(session, UUID(int=0), period, election)),  # type: ignore[arg-type]
  )
  assert sum(isinstance(result, dict) for result in results) > 200


def test_a_saved_election(service: Callable[..., Callable[..., Any]]) -> None:
  results = _check(
    "tax_election",
    service(
      lambda session, period, election: tax_depreciation_election.save_tax_depreciation_election(session, UUID(int=0), UUID(int=1), period, election)  # type: ignore[arg-type]
    ),
  )
  assert sum(isinstance(result, dict) for result in results) > 150


def test_the_checklist_catalogue() -> None:
  (case,) = load_parity("closing/checklist_catalogue.expected.json.gz").cases
  assert list(BOKSLUT_CHECKLIST) == case.result


def test_the_checklist() -> None:
  def checklist(accounts: list[Row] | None, readiness: Row | None, period_end: str, framework: Any, rows: list[Row]) -> Row:
    states = compute_auto_states(accounts, ChecklistReadiness(**readiness) if readiness else None, period_end, framework)
    assembled = assemble_checklist({"id": "fp", "name": "2026", "period_start": "2026-01-01", "period_end": period_end}, states, rows)
    shown = ("key", "auto_state", "stored_state", "effective_state", "note", "done_by", "done_at")
    return {"states": states, "items": [{key: item[key] for key in shown} for item in assembled["items"]], "summary": assembled["summary"]}  # type: ignore[literal-required]

  _check("checklist", checklist)
