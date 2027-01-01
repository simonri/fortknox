"""Whether a skill is relevant to a company (port of src/lib/agent-skills/applicability.ts): the one place that evaluates
`SkillApplicability`."""

from dataclasses import dataclass
from typing import Any, Literal

from api.agent.skills.types import SkillApplicability
from api.companies.entity_type import EntityType, by_entity_type, is_entity_type


@dataclass(frozen=True, slots=True)
class SkillCompanyContext:
  # The stored legal form (company_settings.entity_type). None or an unknown value is unresolved: the entity condition is then
  # not applied, so a misconfigured company still sees the skill.
  entity_type: Any
  has_employees: bool
  vat_registered: bool


def _form_tag(entity_type: EntityType) -> Literal["AB", "EF"] | None:
  """The tag a legal form answers to. An association answers to none (members instead of owners; an ekonomisk förening files
  INK2, but AB skills speak of aktiekapital, ABL and aktieägare), so a skill written for AB or EF only stays hidden for it."""
  tags: dict[str, Literal["AB", "EF"] | None] = {
    "aktiebolag": "AB",
    "enskild_firma": "EF",
    "ideell_forening": None,
    "ekonomisk_forening": None,
    "bostadsrattsforening": None,
  }
  return by_entity_type(entity_type, tags)


def _applies_to_form(tag: str | None, entity_type: Any) -> bool:
  if not tag or tag == "both" or not is_entity_type(entity_type):
    return True
  return _form_tag(entity_type) == tag


def skill_applies_to_company(applicability: SkillApplicability | None, company: SkillCompanyContext) -> bool:
  """Every condition is optional and ANDed; a skill without applicability applies everywhere."""
  if not applicability:
    return True
  requires = applicability.get("requires") or []
  return (
    _applies_to_form(applicability.get("entity_type"), company.entity_type)
    and (company.has_employees or "employees" not in requires)
    and (company.vat_registered or "vat_registered" not in requires)
  )
