"""The body of a flow an AI saves (agent.api.03): the build cases of src/lib/agent-skills/__tests__/own-skill-body.test.ts. What
"Redigera" does with a saved body is apps/web/src/lib/agent-skills/own-skill-body.test.ts, whose BUILT is pinned here."""

import json
import re
from dataclasses import astuple
from pathlib import Path
from typing import Literal

import pytest
from api.agent.skills.creator_chat import CreatorSummary, CreatorTurn
from api.agent.skills.own_skill_body import OWN_SKILL_COPY, OwnSkillCopy, build_own_skill, build_own_text
from api.agent.skills.validation import markdown_problems

WEB = Path(__file__).resolve().parents[6] / "apps/web/src"
COPY = OwnSkillCopy(
  intro="Företagets egna instruktioner.",
  task_heading="Uppgift",
  steps_heading="Steg",
  rules_heading="Regler",
  approval_line="Inget bokförs utan att användaren godkänt det.",
  locked_line="Rör aldrig låsta eller stängda perioder.",
  told_heading="Så beskrev användaren det",
  added_label="Tillagt:",
)
SUMMARY: CreatorSummary = {
  "kind": "summary",
  "name": "Månadens leverantörsfakturor",
  "lede": "Varje månad går Claude igenom leverantörsfakturorna.",
  "steps": ["Hämta fakturorna.", "Kolla momsen."],
  "rules": ["Flagga fel moms."],
  "facts": ["Varje månad"],
}
TOLD = "Gå igenom fakturorna varje månad."
TURNS: list[CreatorTurn] = [{"question": "Alla leverantörer?", "answer": "Bara återkommande."}]
EXTRA = ["Hyran kommer den 25:e."]


class TestBuildOwnSkill:
  def test_writes_a_body_that_passes_the_skill_validator(self) -> None:
    skill = build_own_skill(SUMMARY, told=TOLD, turns=TURNS, extra=EXTRA, copy=COPY)
    assert (skill["name"], skill["description"]) == ("Månadens leverantörsfakturor", SUMMARY["lede"])
    web_test = (WEB / "lib/agent-skills/own-skill-body.test.ts").read_text()
    built = re.search(r"const BUILT = `(.*?)`;?\n", web_test, re.DOTALL)
    assert built is not None
    assert skill["body"] == built[1].replace("${DESCRIPTION}", SUMMARY["lede"])
    assert markdown_problems(skill["body"]) == []

  def test_keeps_the_approval_and_locked_period_rules_when_the_summary_has_none(self) -> None:
    skill = build_own_skill({**SUMMARY, "rules": []}, told=TOLD, turns=[], extra=[], copy=COPY)
    assert "## Regler\n\n- Inget bokförs utan att användaren godkänt det." in skill["body"]

  def test_leaves_out_how_the_user_described_it_when_the_user_said_nothing(self) -> None:
    skill = build_own_skill(SUMMARY, told="", turns=[], extra=[], copy=COPY)
    assert COPY.told_heading not in skill["body"]
    assert skill["body"].endswith("\n")

  def test_strips_what_the_validator_rejects_from_what_the_user_typed(self) -> None:
    skill = build_own_skill({**SUMMARY, "name": "Lön <b>{x}</b>"}, told="Kör `rm` <script>", turns=TURNS, extra=EXTRA, copy=COPY)
    assert markdown_problems(skill["body"]) == []
    assert skill["name"] == "Lön bx/b"


def test_own_text_keeps_its_paragraphs_under_the_name_and_one_line() -> None:
  assert build_own_text(" Representation ", "Så bokför\nvi", "\n\nMoms dras.\n\n- Källa: ML\n") == {
    "name": "Representation",
    "description": "Så bokför vi",
    "body": "# Representation\n\nSå bokför vi\n\nMoms dras.\n\n- Källa: ML\n",
  }


@pytest.mark.parametrize("locale", ["sv", "en"])
def test_the_copy_is_the_creators_strings(locale: Literal["sv", "en"]) -> None:
  creator = json.loads((WEB / f"messages/{locale}.json").read_text())["skills_registry"]["creator"]
  keys = ("intro", "task_heading", "steps_heading", "rules_heading", "approval", "locked", "told_heading", "added")
  assert astuple(OWN_SKILL_COPY[locale]) == tuple(creator[f"body_{key}"] for key in keys)
