"""The rule packs of agent_atom_registry as skills (port of src/lib/agent-skills/atoms.ts). A slug is the registry id as it is
("horizontal/swedish-vat", "vertical/konsult-it"), so it never collides with a workflow's flat slug. Nothing is cached: a
withdrawn pack must be gone at the next load."""

from typing import Any, Final

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.skills.types import Skill
from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.zod import js_length, js_trim
from api.reconciliation import db

log = structlog.get_logger("agent-skills")

_SPACES: Final = js_re(r"\s+")
_SENTENCE_END: Final = js_re(r"[.!?](\s|$)")


def to_summary(description: str | None, max_len: int = 200) -> str:
  """One line of a SKILL.md `description`, which is a long list of triggers: the first sentence when it fits, else the words
  that do. The full text stays in the body. Unchanged when it is already short."""
  text = _SPACES.sub(" ", js_trim(description or ""))
  if js_length(text) <= max_len:
    return text
  stop = _SENTENCE_END.search(text)
  if stop and js_length(text[: stop.start()]) + 1 <= max_len:
    return text[: stop.start() + 1]
  cut = js_slice(text, max_len)
  last_space = cut.rfind(" ")
  return f"{(cut[:last_space] if last_space > 0 else cut).rstrip(" ")}…"


def _skill(row: dict[str, Any], tags: list[str]) -> Skill:
  return {
    "slug": row["id"],
    "name": row["title"] if row["title"] is not None else row["id"],
    "summary": to_summary(row["description"]),
    "tags": tags,
    "body": row["body"],
    "tier": row["tier"],
    "version": row["version"],
    "reviewedAt": row["reviewed_at"],
  }


async def load_atoms_as_skills(session: AsyncSession) -> list[Skill]:
  """The top-level packs whose `mcp_exposed` switch is on; their references resolve by id (load_reference_by_id)."""
  rows = await db.rows(
    session,
    """
    SELECT id, tier, title, description, sni_prefixes, body, version, reviewed_at FROM agent_atom_registry
     WHERE is_active AND mcp_exposed AND parent_atom_id IS NULL ORDER BY id
    """,
  )
  skills: list[Skill] = []
  for row in rows:
    if not row["body"]:
      log.warning("Atom has no body in DB; skipping", atomId=row["id"])
      continue
    sni_root = row["sni_prefixes"][0].split(".")[0] if row["sni_prefixes"] else ""
    skills.append({**_skill(row, [row["tier"], *([f"sni-{sni_root}"] if sni_root else [])]), "description": row["description"]})
  return skills


async def load_reference_by_id(session: AsyncSession, id_: str) -> Skill | None:
  """One reference of a pack, "horizontal/swedish-vat/vat-compliance-reference": the only way to read one, as the catalogue
  leaves them out. None for an unknown id, or when it or its pack is switched off."""
  row = await db.one(
    session,
    """
    SELECT a.id, a.tier, a.title, a.description, a.body, a.version, a.reviewed_at
      FROM agent_atom_registry a JOIN agent_atom_registry parent ON parent.id = a.parent_atom_id AND parent.is_active AND parent.mcp_exposed
     WHERE a.id = :id AND a.is_active AND a.mcp_exposed
    """,
    {"id": id_},
  )
  return _skill(row, [row["tier"], "reference"]) if row and row["body"] else None
