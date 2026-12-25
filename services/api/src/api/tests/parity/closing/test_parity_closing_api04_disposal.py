"""Golden parity of what an asset disposal books (buildAssetDisposalPlan: a plain asset, one the unit engine plans and a K3
component asset, refusals included) and of the jämkning of input VAT (recorded by
docs/port/tools/parity/record_closing_api04_disposal.py)."""

import re
from collections import Counter
from decimal import Decimal
from typing import Any

from api.closing.asset_component_history import ComponentSplit
from api.closing.asset_disposal import build_asset_disposal_plan
from api.closing.asset_jamkning import assess_jamkning, assess_jamkning_eligibility
from api.tests.parity.closing.test_parity_closing_api03_assets import _check


def test_the_disposal_plan() -> None:
  def plan(args: dict[str, Any]) -> dict[str, Any]:
    splits = [ComponentSplit(row["schedule_id"], row["component_id"], Decimal(row["amount"])) for row in args.pop("component_splits", [])]
    return build_asset_disposal_plan(input_=args.pop("input"), component_splits=splits, **args)

  results = _check("disposal_plan", plan)
  refusals = Counter(result for result in results if isinstance(result, str))
  assert set(refusals) >= {
    "later_depreciation_posted",
    "current_depreciation_mismatch",
    "later_value_adjustment",
    "ASSET_BUSINESS_TRANSFER_CONFIRMATION_REQUIRED",
    "ASSET_ADJUSTMENT_DOCUMENT_REQUIRED",
    "",
  }
  plans = [result for result in results if not isinstance(result, str)]
  assert len(plans) > 700
  assert all(sum(bool(plan.get(part)) for plan in plans) > 50 for part in ("components", "written_down", "proceeds_vat"))
  assert {plan["jamkning"]["direction"] for plan in plans} == {"none", "increase", "decrease", "transferred"}


def test_jamkning() -> None:
  def assess(given: dict[str, Any]) -> dict[str, Any]:
    goods = {key: value for key, value in given.items() if re.match("acquisition|disposal_date|category|bas_", key)}
    return {"assessment": assess_jamkning(**given), "eligibility": assess_jamkning_eligibility(**goods)}

  results = _check("jamkning", assess)
  assert {result["assessment"]["reason"] for result in results} == {
    "below_threshold",
    "outside_adjustment_period",
    "scrap",
    "transferred",
    "change_below_five_points",
    "adjustment",
  }
  assert any(result["assessment"]["capped"] for result in results)
