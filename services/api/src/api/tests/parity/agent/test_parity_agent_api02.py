"""Parity of agent.api.02 with Accounted: the instructions the server ships, the agents that carry them, a shared instruction
written out as a SKILL.md and read back, and the probable underlag of a bank row when receipt dates do not parse.
docs/port/tools/parity/record_agent_api02.py records the fixtures."""

import dataclasses
import math
import re
from typing import Any

from api.agent.context.underlag_candidates import score_underlag_candidates
from api.agent.skills.agents import AGENTS
from api.agent.skills.atoms import to_summary
from api.agent.skills.community_repo import (
  BrokenCommunitySkill,
  CommunitySubmission,
  ParsedCommunitySkill,
  community_slug,
  detect_connections,
  github_new_file_url,
  parse_community_skill_md,
  privacy_findings,
  public_body,
  to_community_skill_md,
)
from api.agent.skills.workflows import kvittojakten_skills, workflow_skills
from api.money import from_double
from api.tests.parity.conftest import ParityCase, load_parity, parity_diff

# What RULINGS 17 leaves out: Accounted sells Peppol with its paid plans.
PAID_PLANS = [
  ("is gated per company and part of the paid plans: the user", "is gated per company: the user"),
  (
    "); a company on a paid plan has it at once, one without is told to choose a plan and gets Peppol automatically once it pays. Access",
    "). Access",
  ),
  ("gated per company and part of the paid plans: switch", "gated per company: switch"),
  ("); a company on a paid plan has it at once, one without gets it automatically once it pays, and access carries", "); access carries"),
]


def _cases(name: str) -> list[ParityCase]:
  cases = load_parity(f"agent/{name}.expected.json.gz").cases
  assert cases
  return cases


def _branded(value: Any) -> Any:
  """Accounted's text with Fortknox's name; its skill URIs, lower-case identifiers and the repository's name are kept."""
  if isinstance(value, dict):
    return {key: item if key in ("source", "slug") else _branded(item) for key, item in value.items()}
  if isinstance(value, list):
    return [_branded(item) for item in value]
  if not isinstance(value, str):
    return value
  for sold, kept in PAID_PLANS:
    value = value.replace(sold, kept)
  return re.sub(r"Accounted(?!://)", "Fortknox", re.sub(r"\b([Aa])n Accounted(?!://)", r"\1 Fortknox", value))


def test_the_instructions_the_server_ships() -> None:
  ships = {"workflow": workflow_skills, "kvittojakten": kvittojakten_skills}
  for case in _cases("workflow_skills"):
    ours = ships[case.args[0]]
    assert [skill["slug"] for skill in ours] == [skill["slug"] for skill in case.result]
    for skill, theirs in zip(ours, case.result, strict=True):
      assert not parity_diff(skill, _branded(theirs), theirs["slug"])


def test_the_agents_and_what_they_carry() -> None:
  ours = [[id_, dataclasses.asdict(agent)] for id_, agent in AGENTS.items()]
  assert not parity_diff(ours, [[id_, {"agreements": False, **agent}] for id_, agent in _cases("agents")[0].result])


def test_what_a_text_becomes() -> None:
  for case in _cases("community_text"):
    (text,) = case.args
    ours = {
      "slug": community_slug(text),
      "body": public_body(text),
      "connections": detect_connections(text),
      "privacy": privacy_findings(text),
      "url": github_new_file_url("x", text),
      "summary": to_summary(text),
      "short": to_summary(text, 40),
    }
    assert not parity_diff(ours, case.result, repr(text))


def _read(slug: str, text: str) -> dict[str, Any]:
  try:
    skill: ParsedCommunitySkill = parse_community_skill_md(slug, text)
  except BrokenCommunitySkill as broken:
    return {"error": str(broken)}
  fields = dataclasses.asdict(skill)
  return {"submissionId": fields.pop("submission_id"), **fields}


def test_a_shared_instruction_written_out_and_read_back() -> None:
  for case in _cases("community_written"):
    title, description, body = case.args
    text = to_community_skill_md(
      CommunitySubmission(
        slug="en-rutin", title=title, description=description, kind="rules", author="anna", body=body, submission_id="00000000-0000-4000-8000-000000000001"
      )
    )
    assert text == case.result["text"], repr(title)
    assert not parity_diff(_read("en-rutin", text), case.result["parsed"], repr(title))


def test_a_file_from_the_repository() -> None:
  errors = set()
  for case in _cases("community_parsed"):
    ours = _read(*case.args)
    assert not parity_diff(ours, case.result, repr(case.args))
    errors.add(ours.get("error", "").split(":")[0])
  assert errors == {"", "missing frontmatter", "folder name", "frontmatter", "frontmatter is not valid YAML", "name must match the folder name", "body"}


def test_the_probable_underlag_when_receipt_dates_do_not_parse() -> None:
  nan_beside_a_number = 0
  for index, case in enumerate(_cases("underlag_candidates")):
    ours = score_underlag_candidates(*case.args)
    exact = [{**candidate, "confidence": from_double(candidate["confidence"])} for candidate in ours]
    assert not parity_diff(exact, case.result, f"case {index}")
    nan_beside_a_number += len({math.isnan(candidate["confidence"]) for candidate in ours}) == 2
  assert nan_beside_a_number > 20
