"""Parity of agent.api.05 with Accounted: what each intent is, the first prompt it makes of what it captured, what it captures
without the company's rows, and the TIC sections a partial refetch keeps. docs/port/tools/parity/record_agent_api05.py records
the fixtures."""

from typing import Any
from uuid import uuid4

import pytest
from api.agent.composer.tic_fetch import keep_last_known_sections
from api.agent.intents.registry import INTENTS, get_intent
from api.agent.intents.types import AgentIntent, CaptureContext, PromptTemplateInput
from api.reconciliation import db
from api.tests.parity.conftest import load_parity, parity_diff


def intent(intent_id: str) -> AgentIntent:
  found = get_intent(intent_id)
  assert found is not None
  return found


def test_what_each_intent_is() -> None:
  cases = load_parity("agent/intent_shapes.expected.json.gz").cases
  assert [i.id for i in INTENTS] == [case.args[0] for case in cases]
  for case in cases:
    found = intent(case.args[0])
    atoms = {
      "mode": found.atoms.mode,
      "horizontal": list(found.atoms.horizontal),
      "includeCompanyVertical": found.atoms.include_company_vertical,
      "includeCompanyModifiers": found.atoms.include_company_modifiers,
    }
    actual = {
      "buttonLabel": found.button_label,
      "sheetTitle": found.sheet_title,
      "atoms": atoms,
      "tools": list(found.tools),
      "effort": found.thinking_effort,
    }
    assert actual == case.result, found.id


def test_the_first_prompt_of_each_intent() -> None:
  for n, case in enumerate(load_parity("agent/intent_prompts.expected.json.gz").cases):
    intent_id, captured, summary = case.args
    assert intent(intent_id).prompt_template(PromptTemplateInput(captured, summary, [])) == case.result, f"case {n}: {intent_id}"


@pytest.mark.asyncio
async def test_what_is_captured_without_the_companys_rows(monkeypatch: pytest.MonkeyPatch) -> None:
  for n, case in enumerate(load_parity("agent/intent_captures.expected.json.gz").cases):
    intent_id, args, settings = case.args

    async def guarded(*_: Any, row: Any = settings) -> Any:
      return row

    monkeypatch.setattr(db, "guarded", guarded)
    captured = await intent(intent_id).capture(args, CaptureContext(None, uuid4(), uuid4()))  # type: ignore[arg-type]
    assert not parity_diff(captured, case.result), f"case {n}: {intent_id}"


def test_the_sections_a_partial_refetch_keeps() -> None:
  for n, case in enumerate(load_parity("agent/kept_sections.expected.json.gz").cases):
    assert keep_last_known_sections(*case.args) == case.result, f"case {n}"
