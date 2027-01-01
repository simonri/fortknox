"""Skills over MCP (port of src/lib/agent-skills/types.ts): the instructions the server ships alongside its tools.

A `workflow` skill is a static Markdown document on how to compose the tools for a real job (month-end close, VAT review). The
`horizontal`, `vertical` and `modifier` ones are the rule packs of agent_atom_registry, `community` what companies shared and
`own` what the company wrote itself.
"""

from typing import Any, Final, Literal, TypedDict
from urllib.parse import quote, unquote

type CommunityKind = Literal["workflow", "rules", "analysis"]
type SkillTier = Literal["workflow", "horizontal", "vertical", "modifier", "community", "own"]


class SkillApplicability(TypedDict, total=False):
  """When a skill is relevant to a company; every condition is optional and ANDed, and only
  api.agent.skills.applicability evaluates it. AB and EF are short tags, never the stored legal form."""

  entity_type: Literal["AB", "EF", "both"]
  requires: list[Literal["employees", "vat_registered"]]


class _SkillBase(TypedDict):
  # Used in tool arguments and resource URIs: flat for a workflow ("month-end-close"), the registry id for an atom
  # ("vertical/konsult-it"), "own/<id>" for an own item.
  slug: str
  name: str
  # One line, as gnubok_list_skills shows it.
  summary: str
  tags: list[str]
  # The whole Markdown.
  body: str
  tier: SkillTier


class Skill(_SkillBase, total=False):
  """A skill as the page and the tools send it: the keys are wire names."""

  version: int | None
  reviewedAt: str | None
  source: Literal["accounted", "community", "own"]
  itemKind: CommunityKind
  # Who saved an own item, when the caller asked: {name, deleted}, never an e-mail.
  createdBy: dict[str, Any] | None
  # An atom's full SKILL.md description, the trigger text a host matches a task against.
  description: str
  applicability: SkillApplicability


SKILL_MIME_TYPE: Final = "text/markdown"

# A wire identifier, kept (RULINGS 3).
SKILL_URI_PREFIX: Final = "Accounted://skill/"


def skill_uri(slug: str) -> str:
  """An atom id's slashes are encoded, so the URI stays well-formed."""
  return f"{SKILL_URI_PREFIX}{quote(slug, safe="-_.!~*'()")}"


def skill_slug_from_uri(uri: str) -> str | None:
  raw = uri.removeprefix(SKILL_URI_PREFIX)
  if raw == uri or not raw:
    return None
  try:
    return unquote(raw, errors="strict")
  except UnicodeDecodeError:
    return raw
