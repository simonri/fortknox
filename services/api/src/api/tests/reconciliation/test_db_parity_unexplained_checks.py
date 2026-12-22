"""The unexplained checks and their registry against Node (record_reconciliation_unexplained.py): the six checks run and
explained over the scenarios of the TS suites (checks.test.ts, refusals.test.ts) on the same company, here in the
database, and the queue, the briefing, each check and each explanation as registry.ts answers them. Every status,
difference, side, sentence, refusal, part, item, handle, note and next action is compared; the definitions are compared
whole.

The reports the checks read are reports' stubs: they answer what Accounted's answered on the scenario
(unexplained_world.answer_reports)."""

from dataclasses import fields
from datetime import datetime
from typing import Any

import pytest
from api.reconciliation.unexplained import (
  CHECK_DEFINITIONS,
  UnexplainedAnswer,
  explain_unexplained,
  get_unexplained_check,
  list_unexplained,
  summarize_unexplained,
)
from api.tests.parity.conftest import UNDEFINED, load_parity, parity_diff
from api.tests.reconciliation.unexplained_world import CO, SCENARIOS, TODAY, answer_reports, insert_world
from sqlalchemy.ext.asyncio import AsyncSession


def _comparable(result: dict[str, Any]) -> dict[str, Any]:
  """Without the source (each side's own object), its fetch time as an instant: PostgREST and the TS fixture write
  the same one differently."""
  out = {k: v for k, v in result.items() if k != "source"}
  if "balance_fetched_at" in (out.get("facts") or {}):
    out["facts"] = {**out["facts"], "balance_fetched_at": datetime.fromisoformat(out["facts"]["balance_fetched_at"]).isoformat()}
  return out


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", list(SCENARIOS))
async def test_the_checks_answer_what_accounted_answers(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
  ctx = await insert_world(session, scenario)
  answer_reports(monkeypatch, scenario)

  for check in CHECK_DEFINITIONS:
    expected = SCENARIOS[scenario]["checks"][check.id]
    runs = await check.run(ctx)
    actual = [{"result": _comparable(dict(run)), "breakdown": await check.explain(ctx, run)} for run in runs]
    wanted = [{"result": _comparable(e["result"]), "breakdown": e["breakdown"]} for e in expected]
    assert parity_diff(actual, wanted, check.id, signed_zero=False) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", list(SCENARIOS))
async def test_the_registry_answers_what_accounted_answers(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
  await insert_world(session, scenario)
  answer_reports(monkeypatch, scenario)
  expected = SCENARIOS[scenario]["registry"]

  assert parity_diff(await list_unexplained(session, CO, today=TODAY), expected["list"], "list", signed_zero=False) == []
  assert parity_diff(await summarize_unexplained(session, CO, today=TODAY), expected["briefing"], "briefing", signed_zero=False) == []
  for check_id, wanted in expected["checks"].items():
    outcome = await get_unexplained_check(session, CO, check_id, today=TODAY)
    assert isinstance(outcome, UnexplainedAnswer)
    actual, wanted = ({**answer, "results": [_comparable(r) for r in answer["results"]]} for answer in (outcome.data, wanted))
    assert parity_diff(actual, wanted, check_id, signed_zero=False) == []
  assert expected["explanations"]
  for e in expected["explanations"]:
    explained = await explain_unexplained(session, CO, e["check_id"], e["params"], limit=e["limit"], today=TODAY)
    if e["outcome"]["ok"]:
      assert isinstance(explained, UnexplainedAnswer)
      assert parity_diff(explained.data, e["outcome"]["data"], str(e["params"]), signed_zero=False) == []
    else:
      refusal = {"ok": explained.ok, "code": explained.code, "messageSv": explained.message_sv, "details": explained.details}
      assert parity_diff(refusal, e["outcome"], str(e["params"])) == []


def test_every_check_has_an_ok_and_an_unexplained_scenario() -> None:
  """checks.test.ts "coverage", with a cannot_check beside them."""
  seen = {(check_id, e["result"]["status"]) for s in SCENARIOS.values() for check_id, runs in s["checks"].items() for e in runs}
  assert seen == {(check.id, status) for check in CHECK_DEFINITIONS for status in ("ok", "unexplained", "cannot_check")} - {
    ("unbooked_bank_lines_overdue", "cannot_check")
  }


def test_the_definitions_are_accounteds() -> None:
  recorded = load_parity("reconciliation/unexplained_definitions.expected.json.gz").cases[0].result
  own = [{f.name: getattr(check, f.name) for f in fields(check) if f.name not in ("run", "explain")} for check in CHECK_DEFINITIONS]
  assert UNDEFINED not in recorded
  assert parity_diff(own, recorded) == []
