"""What the judge's tests share: the built company, loaded once, and how a figure read from it is held against the answer
key. Only imported when the judge is collected (conftest.py), so a missing company stops the run with the fix."""

from typing import Any

from api.tests.sim.company import load_sim_company
from api.tests.sim.doors import Answer
from api.tests.sim.generate import YearEnd

COMPANY = load_sim_company()
KEY, STATE = COMPANY.key, COMPANY.state

CLOSED_YEARS = [event.year for event in COMPANY.plan.events if isinstance(event, YearEnd)]


async def call(name: str, **args: Any) -> Answer:
  return await COMPANY.doors.call(name, args)


async def report_of(year: int) -> dict[str, Any]:
  """The årsredovisning as the preview tool shows it."""
  return (await call("gnubok_preview_arsredovisning", fiscal_period_id=STATE.fiscal_periods[year]))["report"]


async def trial_balance(year: int) -> Answer:
  return await call("gnubok_get_trial_balance", period_id=STATE.fiscal_periods[year])


def assert_ore(actual: Any, expected: Any) -> None:
  """toBeCloseTo(expected, 2)."""
  assert abs(float(actual) - float(expected)) < 0.005, f"{actual} against {expected}"


def assert_kronor(actual: Any, expected: Any) -> None:
  """Statements print whole kronor, so a row may sit one krona from the key."""
  assert abs(float(actual) - float(expected)) <= 1, f"{actual} against {expected}"
