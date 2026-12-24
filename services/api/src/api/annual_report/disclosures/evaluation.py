"""The disclosure matrix (src/lib/bokslut/arsredovisning/disclosures/index.ts): every requirement of the årsredovisning with its
source, when it applies and how it is met, and the one evaluation the document, the completeness check and the editor read.

Later phases add a requirement list to DISCLOSURE_REQUIREMENTS, and feed facts through DisclosureFacts. Ids and codes are stable:
answers are stored under the id, agents and the UI match on the code.
"""

from collections.abc import Iterable, Mapping
from typing import Any

from api.annual_report.compliance_types import AnnualReportComplianceIssue
from api.annual_report.disclosures.k3_mindre import K3_MINDRE_REQUIREMENTS
from api.annual_report.disclosures.types import (
  DisclosureAnswer,
  DisclosureContext,
  DisclosureEvaluation,
  DisclosureFramework,
  DisclosureRequirement,
  DisclosureSize,
)
from api.common.zod import js_trim

# Every requirement the product knows, in document order within each placement.
DISCLOSURE_REQUIREMENTS: tuple[DisclosureRequirement, ...] = K3_MINDRE_REQUIREMENTS


def requirements_for(framework: DisclosureFramework, size: DisclosureSize) -> list[DisclosureRequirement]:
  return [r for r in DISCLOSURE_REQUIREMENTS if framework in r.frameworks and size in r.sizes]


def _has_text(answer: DisclosureAnswer) -> bool:
  return bool(js_trim(answer.get("text") or ""))


def _content_given(requirement: DisclosureRequirement, answer: DisclosureAnswer, ctx: DisclosureContext) -> bool:
  """Whether what the requirement asks for (beyond "does it apply") is given."""
  satisfied = requirement.satisfied_by_facts(ctx) if requirement.satisfied_by_facts else None
  # A generated requirement is met unless the books say the generator could not produce it.
  if requirement.producer == "generated":
    return satisfied is not False
  if satisfied:
    return True
  if requirement.producer == "confirmed":
    return answer.get("confirmed") is True
  # typed: a choice (one that prints no text of its own also needs the typed text), or the typed text.
  if requirement.choices:
    choice = next((c for c in requirement.choices if c.value == answer.get("choice")), None)
    return choice is not None and (choice.text is not None or _has_text(answer))
  return _has_text(answer)


def evaluate_requirement(requirement: DisclosureRequirement, ctx: DisclosureContext) -> DisclosureEvaluation:
  answer = ctx.answers.get(requirement.id) or DisclosureAnswer()
  applicability = requirement.applicability(ctx)
  result: DisclosureEvaluation = {
    "id": requirement.id,
    "code": requirement.code,
    "title": requirement.title,
    "concept": requirement.concept,
    "sources": list(requirement.sources),
    "placement": requirement.placement,
    "producer": requirement.producer,
    "applicability": applicability,
    "question": requirement.question,
    "text_label": requirement.text_label,
    "confirmation": requirement.confirmation,
    "choices": [{"value": c.value, "label": c.label, "text": c.text} for c in requirement.choices],
    "hint": requirement.hint(ctx) if requirement.hint else None,
    "existing": requirement.existing,
    "status": "met",
    "content": None,
    "message": None,
  }
  missing: DisclosureEvaluation = {**result, "status": "missing", "message": requirement.missing_message}
  if applicability == "not_applicable":
    return {**result, "status": "not_applicable"}
  if requirement.unsupported and requirement.unsupported.when(ctx, answer):
    return {**result, "status": "unsupported", "message": requirement.unsupported.message, "code": requirement.unsupported.code}
  # Met by a field or check of its own; the matrix lists it, nothing to ask.
  if requirement.existing:
    return result
  if applicability == "ask":
    if answer.get("applies") is None:
      return missing
    if answer.get("applies") is False:
      return {**result, "content": requirement.render_none}
  if not _content_given(requirement, answer, ctx):
    return missing
  return {**result, "content": requirement.render(ctx, answer) if requirement.render else None}


def evaluate_disclosures(ctx: DisclosureContext) -> list[DisclosureEvaluation]:
  """Evaluate the matrix for a report."""
  return [evaluate_requirement(requirement, ctx) for requirement in requirements_for(ctx.framework, ctx.size)]


def disclosure_issues(evaluations: Iterable[DisclosureEvaluation]) -> list[AnnualReportComplianceIssue]:
  """Completeness issues: one error per requirement that is missing or not supported."""
  issues: list[AnnualReportComplianceIssue] = []
  for evaluation in evaluations:
    if evaluation["status"] not in ("missing", "unsupported"):
      continue
    message = evaluation["message"]
    issue: AnnualReportComplianceIssue = {
      "code": evaluation["code"],
      "severity": "error",
      "section": "management_report" if evaluation["placement"] == "management_report" else "notes",
      "message": f"{evaluation['title']}: uppgift saknas." if message is None else message,
    }
    if evaluation["status"] == "missing":
      issue["remediation"] = "Besvara frågan under K3-upplysningar på årsredovisningssidan och klicka på Spara texten."
    issues.append(issue)
  return issues


def normalize_disclosure_answers(value: Any) -> dict[str, DisclosureAnswer]:
  """Stored answers, keeping only known ids and the four answer fields."""
  if not isinstance(value, Mapping):
    return {}
  known = {requirement.id for requirement in DISCLOSURE_REQUIREMENTS}
  out: dict[str, DisclosureAnswer] = {}
  for id_, raw in value.items():
    if id_ not in known or not isinstance(raw, Mapping):
      continue
    answer: DisclosureAnswer = {}
    if isinstance(applies := raw.get("applies"), bool):
      answer["applies"] = applies
    if isinstance(text := raw.get("text"), str) and js_trim(text):
      answer["text"] = text
    if isinstance(choice := raw.get("choice"), str) and choice:
      answer["choice"] = choice
    if raw.get("confirmed") is True:
      answer["confirmed"] = True
    if answer:
      out[id_] = answer
  return out
