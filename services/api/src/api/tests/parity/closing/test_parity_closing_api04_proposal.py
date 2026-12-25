"""Golden parity of the year's proposed planenlig avskrivning (proposeAnnualPostings) over registers of plain,
unit-planned and K3 component assets (recorded by docs/port/tools/parity/record_closing_api04_proposal.py)."""

import asyncio
from collections.abc import Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.closing import depreciation_postings, repository
from api.closing.asset_component_history import ComponentSplit
from api.closing.repository import PeriodRow
from api.tests.parity.closing.test_parity_closing_api02 import _snake
from api.tests.parity.closing.test_parity_closing_api03_assets import _check

type Row = dict[str, Any]


def test_the_proposal(monkeypatch: pytest.MonkeyPatch) -> None:
  tables: dict[str, list[Row]] = {}
  current = ""

  async def period(*_: Any) -> PeriodRow:
    (found,) = [row for row in tables["fiscal_periods"] if row["id"] == current]
    # The reads below take the period from the case, not from this id.
    return PeriodRow(str(UUID(int=0)), found["name"], found["period_start"], found["period_end"])

  async def assets(*_: Any) -> list[Row]:
    return tables["assets"]

  async def spans(*_: Any) -> list[Row]:
    return tables["fiscal_periods"]

  async def in_period(*_: Any) -> dict[str, Row]:
    return {row["asset_id"]: row for row in tables["depreciation_schedules"] if row["fiscal_period_id"] == current}

  async def posted(*_: Any, **__: Any) -> list[Row]:
    elsewhere = [row for row in tables["depreciation_schedules"] if row["fiscal_period_id"] != current and row["journal_entry_id"]]
    return [{**row, **row["fiscal_period"], "planned_depreciation": Decimal(row["planned_depreciation"])} for row in elsewhere]

  async def splits(_: Any, __: Any, schedule_ids: Sequence[str]) -> list[ComponentSplit]:
    rows = tables["depreciation_schedule_components"]
    return [ComponentSplit(row["schedule_id"], row["component_id"], Decimal(row["amount"])) for row in rows if row["schedule_id"] in schedule_ids]

  monkeypatch.setattr(repository, "fiscal_period", period)
  monkeypatch.setattr(repository, "fiscal_period_spans", spans)
  monkeypatch.setattr(repository, "period_depreciation_schedules", in_period)
  monkeypatch.setattr(repository, "posted_depreciation_schedules", posted)
  monkeypatch.setattr(depreciation_postings, "list_assets", assets)
  monkeypatch.setattr(depreciation_postings, "load_component_splits", splits)

  def proposal(register: dict[str, list[Row]], period_id: str) -> Row:
    nonlocal tables, current
    tables, current = register, period_id
    answer = asyncio.run(depreciation_postings.propose_annual_postings(None, UUID(int=0), period_id))  # type: ignore[arg-type]
    items = [{"assetId": item["asset"]["id"], **{key: value for key, value in item.items() if key != "asset"}} for item in answer["items"]]
    return _snake({"items": items, "totalAmount": answer["totalAmount"]})

  items = [item for result in _check("depreciation_proposal", proposal) for item in result["items"]]
  assert len(items) > 500
  assert sum("components" in item for item in items) > 100
  assert sum(item["existing_journal_entry_id"] is not None for item in items) > 20
