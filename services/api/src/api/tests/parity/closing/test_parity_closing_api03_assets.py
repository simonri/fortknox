"""Golden parity of the asset register's wire shapes, the plan of a component patch and the split of an opening over the
components (recorded by docs/port/tools/parity/record_closing_api03_assets.py). The request schemas, the rules and the
other preview views are pinned by tests/parity/assets."""

from collections.abc import Callable
from typing import Any

from api.closing.asset_api import AssetViewSchema, asset_view, disposal_preview_view
from api.closing.asset_k3_components import allocate_opening_to_components
from api.closing.asset_register import plan_component_patch
from api.common.js_json import to_js_value
from api.common.zod import safe_parse
from api.tests.parity.closing.test_parity_closing_api02 import _snake
from api.tests.parity.conftest import Throws, load_parity, parity_diff


def _check(name: str, port: Callable[..., Any]) -> list[Any]:
  """Every case's result, compared with the recorded one: a refusal by its message."""
  failures: list[str] = []
  results = []
  for index, case in enumerate(load_parity(f"closing/{name}.expected.json.gz").cases):
    try:
      answer = port(*(_snake(arg) for arg in case.args))
    except Exception as error:
      answer = str(error)
    expected = case.result.message if isinstance(case.result, Throws) else _snake(case.result)
    failures += parity_diff(answer, expected, f"case {index}", signed_zero=False)
    results.append(answer)
  report = "\n".join(failures[:30])
  assert not failures, f"{len(failures)} differences\n{report}"
  return results


def test_the_asset_as_every_door_returns_it() -> None:
  def view(asset: dict[str, Any], posted: bool) -> dict[str, Any]:
    shown = asset_view(asset, posted)
    return {"view": shown, "valid": safe_parse(AssetViewSchema, to_js_value(shown)).success}

  results = _check("asset_view", view)
  assert all(result["valid"] for result in results)
  assert {result["view"]["deletable"] for result in results} == {True, False}


def test_the_disposal_plan_as_the_approver_sees_it() -> None:
  _check("disposal_view", disposal_preview_view)


def test_the_plan_of_a_component_patch() -> None:
  results = _check("component_patch", plan_component_patch)
  plans = [result for result in results if not isinstance(result, str)]
  assert len(plans) > 300
  assert len(results) - len(plans) > 300
  assert all(sum(bool(getattr(plan, part)) for plan in plans) > 50 for part in ("deletes", "updates", "inserts"))


def test_an_opening_split_over_the_components() -> None:
  _check("allocate_opening", lambda components, opening, acquired: allocate_opening_to_components(components, opening["amount"], opening["date"], acquired))
