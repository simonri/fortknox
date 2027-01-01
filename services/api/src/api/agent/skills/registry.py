"""The ten skills the Skills page shows, in display order (port of src/lib/agent-skills/registry.ts). The swedish-* rule packs
and the other workflow skills stay background knowledge the agent loads on its own."""

from collections.abc import Mapping
from typing import Final, Literal, TypeGuard

from api.agent.skills.workflows import AiClient, kvittojakten_slug

type RegistrySkillId = Literal[
  "bookkeep",
  "kvittojakten",
  "reconcile-month",
  "month-end-close",
  "quarterly-vat-review",
  "payroll-monthly",
  "invoicing-rules",
  "kreditfaktura-process",
  "year-end-close",
  "tax-planning",
]

REGISTRY_SKILLS: Final[dict[RegistrySkillId, str]] = {
  "bookkeep": "daily",
  "kvittojakten": "daily",
  "reconcile-month": "month",
  "month-end-close": "month",
  "quarterly-vat-review": "vat",
  "payroll-monthly": "payroll",
  "invoicing-rules": "invoice",
  "kreditfaktura-process": "invoice",
  "year-end-close": "year",
  "tax-planning": "year",
}
"""Each skill's group."""


def is_registry_skill(value: str) -> TypeGuard[RegistrySkillId]:
  return value in REGISTRY_SKILLS


def registry_skill_slug(id_: RegistrySkillId, client: AiClient) -> str:
  """The slug the agent loads: Kvittojakten has one body per client, every other skill a single slug."""
  return kvittojakten_slug(client) if id_ == "kvittojakten" else id_


# Which "Att göra" counts make a skill worth running right now. Skills with no entry are never tagged: VAT and payroll
# deadlines share one count (deadline_action) that does not say which tax is due.
_NOW_CATEGORIES: Final[dict[RegistrySkillId, tuple[str, ...]]] = {
  "bookkeep": ("book_transaction", "book_skattekonto"),
  "kvittojakten": ("verifikat_missing_document", "inbox_document"),
  "reconcile-month": ("reconciliation_due",),
}

# A zero here does not mean done: reconciliation_due answers 0 until the company's first sign-off.
_ZERO_IS_NOT_DONE: Final[frozenset[RegistrySkillId]] = frozenset({"reconcile-month"})


def has_todo_signal(id_: RegistrySkillId) -> bool:
  """Whether an empty count for the skill means "all done"."""
  return id_ in _NOW_CATEGORIES and id_ not in _ZERO_IS_NOT_DONE


def skills_to_do_now(counts: Mapping[str, int]) -> dict[RegistrySkillId, int]:
  """The skills with waiting work, and how many Att göra items each would clear."""
  totals = {id_: sum(max(0, counts.get(category, 0)) for category in categories) for id_, categories in _NOW_CATEGORIES.items()}
  return {id_: total for id_, total in totals.items() if total > 0}
