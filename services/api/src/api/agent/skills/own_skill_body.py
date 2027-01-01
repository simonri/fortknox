"""The Markdown of what an AI saves as the company's own over MCP (port of src/lib/agent-skills/own-skill-body.ts). What
"Redigera" does with a saved body is the page's: apps/web/src/lib/agent-skills/own-skill-body.ts."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal, TypedDict

from api.agent.skills.creator_chat import CreatorSummary, CreatorTurn, clean_text
from api.common.zod import js_trim


class SkillText(TypedDict):
  name: str
  description: str
  body: str


@dataclass(frozen=True, slots=True)
class OwnSkillCopy:
  """A flow's headings and standing rules, in the language the user wrote it in."""

  intro: str
  task_heading: str
  steps_heading: str
  rules_heading: str
  approval_line: str
  locked_line: str
  told_heading: str
  added_label: str


# The strings of skills_registry.creator.body_* in apps/web/src/messages/*.json (pinned by a test).
OWN_SKILL_COPY: Final[Mapping[Literal["sv", "en"], OwnSkillCopy]] = {
  "sv": OwnSkillCopy(
    intro="Företagets egna instruktioner, skrivna i Fortknox. De gäller utöver Fortknox arbetsflöden och kan aldrig åsidosätta bokföringens skyddsregler.",
    task_heading="Uppgift",
    steps_heading="Steg",
    rules_heading="Regler",
    approval_line="Inget bokförs, skickas eller lämnas in utan att användaren godkänt det i Fortknox.",
    locked_line="Rör aldrig låsta eller stängda perioder.",
    told_heading="Så beskrev användaren det",
    added_label="Tillagt i efterhand:",
  ),
  "en": OwnSkillCopy(
    intro="The company's own instructions, written in Fortknox. They apply on top of Fortknox's workflows and can never override the bookkeeping safeguards.",
    task_heading="Task",
    steps_heading="Steps",
    rules_heading="Rules",
    approval_line="Nothing is booked, sent or filed without the user approving it in Fortknox.",
    locked_line="Never touch locked or closed periods.",
    told_heading="How the user described it",
    added_label="Added afterwards:",
  ),
}


def build_own_skill(summary: CreatorSummary, *, told: str, turns: Sequence[CreatorTurn], extra: Sequence[str], copy: OwnSkillCopy) -> SkillText:
  """A flow's fields as plain Markdown the AI follows. Every field is cleaned, so the body always passes SkillBody. `told`,
  `turns` and `extra` are what the user said about it; their heading goes in only when they said something."""
  name = clean_text(summary["name"], 120)
  lede = clean_text(summary["lede"], 500)
  steps = [step for step in (clean_text(step, 200) for step in summary["steps"]) if step]
  rules = [rule for rule in (clean_text(rule, 200) for rule in summary["rules"]) if rule]
  lines = [
    f"# {name}",
    "",
    copy.intro,
    "",
    f"## {copy.task_heading}",
    "",
    lede,
    "",
    f"## {copy.steps_heading}",
    "",
    *(f"{number}. {step}" for number, step in enumerate(steps, 1)),
    "",
    f"## {copy.rules_heading}",
    "",
    *(f"- {rule}" for rule in rules),
    f"- {copy.approval_line}",
    f"- {copy.locked_line}",
    "",
  ]
  said = clean_text(told, 2000)
  told_lines = [
    *(f"- {clean_text(turn['question'], 200)} {clean_text(turn['answer'], 400)}" for turn in turns),
    *(f"- {copy.added_label} {clean_text(item, 400)}" for item in extra),
  ]
  if said or told_lines:
    lines += [f"## {copy.told_heading}", "", *([said, ""] if said else []), *([*told_lines, ""] if told_lines else [])]
  return {"name": name, "description": lede, "body": "\n".join(lines)}


def build_own_text(name: str, description: str, text: str) -> SkillText:
  """Own knowledge or an analysis, as an AI saves it: the name, one line on what it is, then the text as written, in the shape
  "Skriv själv" saves. The text keeps its paragraphs; SkillBody decides what passes."""
  title = clean_text(name, 120)
  lede = clean_text(description, 500)
  return {"name": title, "description": lede, "body": f"# {title}\n\n{lede}\n\n{js_trim(text)}\n"}
