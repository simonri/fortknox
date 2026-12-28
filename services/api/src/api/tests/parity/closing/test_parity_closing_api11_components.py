"""Golden parity of what the replacement of a K3 component books, refusals included, and of the accounts of a nedskrivning
(recorded by docs/port/tools/parity/record_closing_api11_components.py)."""

from collections import Counter
from dataclasses import asdict
from decimal import Decimal
from typing import Any

from api.closing.asset_component_history import ComponentSplit
from api.closing.asset_component_replacement import build_component_replacement_plan
from api.closing.asset_impairment_accounts import impairment_accounts_for, is_goodwill
from api.closing.asset_register import AssetComponentsInvalidError
from api.tests.parity.closing.test_parity_closing_api03_assets import _check


def test_the_replacement_plan() -> None:
  def plan(given: dict[str, Any]) -> dict[str, Any]:
    posted = {row["id"] for row in given["schedules"] if row["journal_entry_id"]}
    splits = [ComponentSplit(row["schedule_id"], row["component_id"], Decimal(row["amount"])) for row in given.pop("splits") if row["schedule_id"] in posted]
    try:
      return build_component_replacement_plan(input_=given.pop("input"), splits=splits, **given)
    except AssetComponentsInvalidError as error:
      return {"refused": error.errors}
    except Exception as error:
      return {"refused": str(error)}

  results = _check("replacement_plan", plan)
  refusals = Counter(str(result["refused"]) for result in results if "refused" in result)
  assert set(refusals) >= {
    "later_depreciation_posted",
    "year_depreciated",
    "earlier_year_unposted",
    "not_active",
    "last_component",
    "impaired",
    "ASSET_COMPONENT_NOT_FOUND",
    "Fiscal period not found",
  }
  plans = [result["plan"] for result in results if "plan" in result]
  assert len(plans) > 400
  assert all(sum(bool(plan[part]) for plan in plans) > 100 for part in ("depreciation_to_date", "accumulated_cleared", "new_component"))
  assert all(sum(line["debit_amount"] - line["credit_amount"] for line in plan["lines"]) == 0 for plan in plans if plan["carrying_amount"] >= 0)


def test_the_accounts_of_a_nedskrivning() -> None:
  results = _check("impairment_accounts", lambda asset: {**asdict(impairment_accounts_for(asset)), "goodwill": is_goodwill(asset)})
  assert sum(result["goodwill"] for result in results) == 90
  # The sibling as a company account: 1128 beside 1129.
  assert "1128" in {result["accumulated"] for result in results}
