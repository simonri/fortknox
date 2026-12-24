"""Integrity of the payroll scenario catalogue itself: ids, citations, published anchors and the internal arithmetic of
the todo data, so a scenario cannot rot while it waits for its feature (port of Accounted's
src/lib/salary/__tests__/scenarios/catalogue.test.ts).

The law-baseline and vacation-liability areas are salary.delta.11's: their runs are strict xfails until their data files
exist, loaded by module name."""

import json
import re
from collections.abc import Sequence
from dataclasses import asdict
from importlib import import_module
from typing import Any

import pytest
from api.money import round_ore_double
from api.tests.port_manifest import behind_pin
from api.tests.salary.scenarios.agreements_scenarios import AGREEMENT_SCENARIOS, PremiumExpected, PremiumInputs, SickTopUpExpected
from api.tests.salary.scenarios.catalogue import Scenario

SCENARIOS = "src/lib/salary/__tests__/scenarios"

law_data = behind_pin("files", f"{SCENARIOS}/law-baseline.scenarios.ts", "LAW_SCENARIOS in law_baseline_scenarios.py")
liability_data = behind_pin("files", f"{SCENARIOS}/vacation-liability.scenarios.ts", "LIABILITY_SCENARIOS in vacation_liability_scenarios.py")

every_area = pytest.mark.parametrize(
  ("prefix", "area", "module", "name"),
  [
    pytest.param("LB", "law-baseline", "law_baseline_scenarios", "LAW_SCENARIOS", marks=law_data, id="law-baseline"),
    pytest.param("VL", "vacation-liability", "vacation_liability_scenarios", "LIABILITY_SCENARIOS", marks=liability_data, id="vacation-liability"),
    pytest.param("AG", "agreement", "agreements_scenarios", "AGREEMENT_SCENARIOS", id="agreement"),
  ],
)


def load(module: str, name: str) -> Sequence[Scenario[Any, Any]]:
  scenarios = getattr(import_module(f"api.tests.salary.scenarios.{module}"), name)
  assert scenarios
  return scenarios


class TestPayrollScenarioCatalogue:
  @every_area
  def test_has_unique_ids_matching_their_area(self, prefix: str, area: str, module: str, name: str) -> None:
    scenarios = load(module, name)
    ids = [s.id for s in scenarios]
    assert len(set(ids)) == len(ids)
    for s in scenarios:
      assert s.area == area
      assert re.fullmatch(rf"{prefix}-\d{{2}}", s.id)

  @every_area
  def test_gives_every_scenario_a_formula_and_a_source_every_suspected_bug_a_note_and_every_todo_its_missing_capability(
    self, prefix: str, area: str, module: str, name: str
  ) -> None:
    for s in load(module, name):
      assert len(s.formula) > 20, s.id
      assert len(s.sources) > 0, s.id
      assert all(src.ref for src in s.sources), s.id
      if s.status == "engine-bug":
        assert len(s.note or "") > 40, s.id
      if s.status == "todo":
        assert len(s.todo_reason or "") > 20, s.id

  @every_area
  def test_reproduces_every_published_worked_example_from_the_cited_formula(self, prefix: str, area: str, module: str, name: str) -> None:
    for s in load(module, name):
      for a in s.anchors:
        assert abs(a.computed - a.published) <= a.tolerance, f"{s.id}: {a.label}"

  @every_area
  def test_carries_no_em_or_en_dash(self, prefix: str, area: str, module: str, name: str) -> None:
    for s in load(module, name):
      assert not re.search("[\u2013\u2014]", json.dumps(asdict(s), ensure_ascii=False)), s.id

  def test_keeps_the_todo_premium_data_internally_consistent(self) -> None:
    checked = 0
    for s in AGREEMENT_SCENARIOS:
      if not isinstance(s.inputs, PremiumInputs) or not isinstance(s.expected, PremiumExpected):
        continue
      rules = {r.id: r for r in s.inputs.rules}
      total = 0.0
      for line in s.expected.lines:
        where = f"{s.id} {line.rule} {line.date}"
        assert line.amount == round_ore_double(line.hours * line.rate_per_hour), where
        assert line.hours > 0, where
        assert s.inputs.period.start <= line.date <= s.inputs.period.end, where
        assert line.rule in rules, where
        rule = rules[line.rule]
        assert rule.valid_from is None or line.date >= rule.valid_from, where
        assert rule.valid_to is None or line.date <= rule.valid_to, where
        total = round_ore_double(total + line.amount)
      assert s.expected.total == total, s.id
      checked += 1
    assert checked == sum(s.kind == "premium" for s in AGREEMENT_SCENARIOS) > 0

  def test_keeps_the_todo_sick_top_up_data_internally_consistent(self) -> None:
    checked = 0
    for s in AGREEMENT_SCENARIOS:
      e = s.expected
      if not isinstance(e, SickTopUpExpected):
        continue
      assert round_ore_double(e.deduction_per_day + e.top_up_per_day) == e.full_calendar_day, s.id
      assert e.deduction_per_day <= e.full_calendar_day, s.id
      assert e.total_deduction == round_ore_double(e.days * e.deduction_per_day), s.id
      assert e.total_top_up == round_ore_double(e.days * e.top_up_per_day), s.id
      checked += 1
    assert checked == sum(s.kind == "sick-topup" for s in AGREEMENT_SCENARIOS) > 0

  @liability_data
  def test_keeps_the_todo_true_up_data_internally_consistent(self) -> None:
    true_ups = [s for s in load("vacation_liability_scenarios", "LIABILITY_SCENARIOS") if s.kind == "true-up"]
    assert true_ups
    for s in true_ups:
      assert s.expected.entry_2920 == round_ore_double(s.expected.target_2920 - s.inputs.booked_2920), s.id
      assert s.expected.entry_2940 == round_ore_double(s.expected.target_2940 - s.inputs.booked_2940), s.id
