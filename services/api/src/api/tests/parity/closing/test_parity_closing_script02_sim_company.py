"""Golden parity of the simulated company: a seed gives Accounted's plan and Accounted's answer key (recorded by
docs/port/tools/parity/record_closing_script02.py)."""

from dataclasses import asdict
from typing import Any

from api.tests.parity.closing.test_parity_closing_api03_assets import _check
from api.tests.sim.answer_key import compute_answer_key
from api.tests.sim.generate import SimScaleName, generate_company


def _recorded_shape(value: Any) -> Any:
  """JSON's shape: string keys, and an optional fact that was not given left out."""
  if isinstance(value, dict):
    return {str(key): _recorded_shape(item) for key, item in value.items() if item is not None}
  if isinstance(value, list | tuple):
    return [_recorded_shape(item) for item in value]
  return value


def test_the_company_of_a_seed_and_what_its_books_must_say() -> None:
  def company(seed: int, scale: SimScaleName) -> dict[str, Any]:
    plan = generate_company(seed, scale)
    return {"plan": _recorded_shape(asdict(plan)), "key": _recorded_shape(asdict(compute_answer_key(plan)))}

  results = _check("sim_company", company)
  assert {event["type"] for result in results for event in result["plan"]["events"]} >= {"credit_note", "corporate_tax_paid", "asset"}
