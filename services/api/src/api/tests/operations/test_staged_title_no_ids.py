"""A staged title never shows a raw id (port of src/lib/operations/__tests__/staged-title-no-ids.test.ts). Its SIE undo case is in
test_import_operations.py; the POS cases wait for agent.api.22, which ports src/lib/operations/pos-sales.ts."""

from importlib import import_module
from typing import Any

import pytest

DAY_ID = "11111111-1111-4111-8111-111111111111"


def _title(preview: dict[str, Any]) -> str:
  operation = import_module("api.operations.pos_sales").POS_SALES_DAY_BOOK
  title: str = operation.mcp.stage.title({"day_id": DAY_ID}, {"day_id": DAY_ID, **preview})
  return title


@pytest.mark.needs_stub("agent:src/lib/operations accrual-schedules, counterparty-setoff, counterparty-templates, k3 and pos-sales operations")
class TestPosDayTitle:
  def test_a_pos_day_is_titled_with_its_business_date_from_the_dry_run(self) -> None:
    assert _title({"business_date": "2026-11-14"}) == "Bokför dagskassa 2026-11-14"

  def test_a_pos_day_without_a_readable_date_is_titled_without_one(self) -> None:
    assert _title({}) == "Bokför dagskassa"
