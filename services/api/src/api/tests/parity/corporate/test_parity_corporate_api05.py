"""Parity of corporate.api.05 (part 2) with Accounted: the registers as the doors answer them, the schedule and the view of an agreement, and
the årsredovisning texts of the commitments. docs/port/tools/parity/record_corporate_api05.py records the fixtures."""

from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import Any

from api.corporate import register_state as state
from api.corporate import view
from api.corporate.commitments.agreements import agreement_view
from api.corporate.commitments.note_text import register_note_texts
from api.corporate.commitments.schedule import manual_agreement_schedule, manual_deadline_note
from api.tests.parity.conftest import ParityCase, load_parity, parity_diff


def _cases(name: str) -> list[ParityCase]:
  cases = load_parity(f"corporate/{name}.expected.json.gz").cases
  assert cases
  return cases


def _grown(candidates: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
  events: list[Mapping[str, Any]] = []
  for candidate in candidates:
    try:
      if candidate["corrects_event_id"]:
        state.check_correction(events, candidate["corrects_event_id"])
      state.replay_share_register([*events, candidate])
    except state.ShareRegisterError:
      continue
    events.append(candidate)
  return events


def test_the_registers_as_the_doors_answer_them() -> None:
  officers = problems = voided = 0
  for case in _cases("registers_views"):
    (given,) = case.args
    events = [*_grown(given["candidates"]), *given["stored"]]
    replay = state.replay_share_register(events, notes="collect")
    data = {
      "as_of": given["as_of"],
      "is_avstamningsbolag": False,
      "setup_completed_at": None,
      "classes": given["classes"],
      "events": events,
      "replay": replay,
      "summary": state.summarize_holdings(replay["ranges"], given["classes"]),
      "parties": {p["party_id"]: p for p in given["parties"]},
      "reconciliation": None,
      "note_problems": replay["note_problems"],
    }
    register, entries, roles = view.share_register_view(data, given["roles"]), view.share_events_view(data), given["roles"]
    result = {"register": register, "events": entries, "roles": view.roles_view(roles) if roles else None}
    assert not parity_diff(result, case.result)
    officers += sum(h["officer"] for h in register["holders"])
    problems += len(register["note_problems"])
    voided += sum(e["voided"] for e in entries)
  assert min(officers, problems, voided) > 10


def test_what_a_manual_agreement_implies() -> None:
  payments = dates = 0
  for case in _cases("commitments_schedule"):
    terms, today = case.args
    schedule = manual_agreement_schedule(terms, today)
    result = {
      "obligations": [asdict(o) for o in schedule.obligations],
      "deadlines": [{**asdict(d), "note": manual_deadline_note(terms["title"], d)} for d in schedule.deadlines],
    }
    assert not parity_diff(result, case.result, str(terms))
    payments += len(schedule.obligations)
    dates += len(schedule.deadlines)
  assert min(payments, dates) > 100


def test_an_agreement_as_the_doors_answer_it() -> None:
  for case in _cases("commitments_agreement"):
    row, obligations, deadlines, today = case.args
    result = agreement_view(row, obligations, {d["source_key"]: d for d in deadlines}, today)
    assert not parity_diff(result, case.result)


def test_what_the_registers_write_in_the_annual_report() -> None:
  parents = set()
  for case in _cases("commitments_notes"):
    texts = register_note_texts(*case.args)
    assert not parity_diff(texts, case.result, str(case.args))
    parents.add(texts["parent_company"] and texts["parent_company"]["name"])
  assert len(parents) > 3
