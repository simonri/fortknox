"""Parity of corporate.api.03 (part 1) with Accounted: the rules of a meeting (justering, signers, deadlines, warnings), the agendas, the
AGM fields of the årsredovisning and the numbering of the paragraphs. docs/port/tools/parity/record_corporate_api03_meetings.py records the
fixtures."""

from dataclasses import asdict
from decimal import Decimal
from typing import Any

from api.corporate.meetings import rules, store, template
from api.tests.parity.conftest import ParityCase, load_parity, parity_diff


def _cases(name: str) -> list[ParityCase]:
  cases = load_parity(f"corporate/meetings_{name}.expected.json.gz").cases
  assert cases
  return cases


def _stored(value: Any) -> Any:
  """Recorded terms as they are read from the database (JSON numbers)."""
  if isinstance(value, dict):
    return {key: _stored(item) for key, item in value.items()}
  if isinstance(value, list):
    return [_stored(item) for item in value]
  return float(value) if isinstance(value, Decimal) else value


def test_the_rules_of_a_meeting() -> None:
  codes, keys, justering = set(), set(), set()
  for case in _cases("rules"):
    meeting, decisions, roles, board_size, today, roles_changed = case.args
    decisions = [{**d, "payload": _stored(d["payload"])} for d in decisions]
    after = rules.board_after_election(rules.plan_role_effects(decisions, roles, meeting["meeting_date"]))
    actual = {
      "justering": rules.justerare_state(meeting, board_size),
      "signers": rules.minutes_signers(meeting, roles),
      "deadlines": [asdict(d) for d in rules.meeting_deadlines(meeting, decisions, today, roles_changed=roles_changed)],
      "board_after": after,
      "warnings": rules.meeting_warnings(meeting, decisions, board_size=board_size, board_after=after),
    }
    assert not parity_diff(actual, case.result, str(case.args))
    codes |= {w["code"] for w in case.result["warnings"]}
    keys |= {d["key"] for d in case.result["deadlines"]}
    justering.add(case.result["justering"])
  assert (len(codes), len(keys), len(justering)) == (8, 4, 6)


def test_the_dividend_per_share() -> None:
  for case in _cases("per_share"):
    assert not parity_diff(rules.dividend_per_share(*case.args), case.result, str(case.args))


def test_the_agenda_of_an_arsstamma() -> None:
  for case in _cases("arsstamma"):
    assert not parity_diff(template.build_arsstamma_template(case.args[0]), case.result, str(case.args))


def test_the_agenda_of_the_other_meetings() -> None:
  for case in _cases("procedural"):
    assert not parity_diff(template.build_procedural_template(*case.args), case.result, str(case.args))


def test_what_the_arsstamma_writes_to_the_annual_report() -> None:
  outcomes = set()
  for case in _cases("agm"):
    meeting, decisions = case.args
    fields = store.agm_fields(meeting, [{**d, "payload": _stored(d["payload"])} for d in decisions])
    assert not parity_diff(fields, case.result, str(case.args))
    outcomes.add(case.result and case.result["agm_disposition_outcome"])
  assert outcomes == {None, "proposal_approved", "alternative_decision"}


def test_the_numbers_of_the_paragraphs() -> None:
  for case in _cases("numbering"):
    decisions, moved_id, item_number = case.args
    actual = {"numbers": [list(pair) for pair in store.renumber(decisions, moved_id, item_number).items()], "next": store.default_item_number(decisions)}
    assert not parity_diff(actual, case.result, str(case.args))


def test_who_attends_a_board_meeting() -> None:
  for case in _cases("attendees"):
    assert not parity_diff(store.board_attendees(case.args[0]), case.result, str(case.args))
