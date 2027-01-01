"""Which knowledge a company's agent gets (the server's part of src/lib/agent-skills/knowledge-list.ts; the catalogue's folders
and notes are the page's)."""

from collections.abc import Iterable, Mapping, Set
from typing import Any


def chosen_knowledge(profile: Mapping[str, Any] | None, installed: Iterable[Mapping[str, Any]]) -> set[str]:
  """What a company has chosen beyond the general items: the industry and company-form items its profile names, and the ones it
  installed (company_skills rows that point at an item)."""
  chosen = {row["atom_id"] for row in installed if row["atom_id"]}
  if profile:
    chosen.update(profile["vertical_atoms"] or [], profile["modifier_atoms"] or [])
  return chosen


def is_active_knowledge(tier: str, id_: str, chosen: Set[str]) -> bool:
  """A general item always, any other when the company has chosen it."""
  return tier == "horizontal" or id_ in chosen
