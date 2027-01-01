"""Publishing what was merged (port of src/lib/agent-skills/community-sync.ts): a folder under community/ in
erp-mafia/accounted-skills becomes a tier 'community' atom, and what is removed there is switched off here.

The repository is public and a push to main is not a review, so an atom is exposed to AIs only when a reviewer approved that
exact text: the submission's approved_body_sha (set when the reviewer opened it as a pull request) or the atom's own
approved_sha (set by "Godkänn och publicera" in the review list). A new or changed text without one waits, unexposed, in the
review list. A text its author withdrew (withdrawn_at, set by the database when the item left review) stays hidden until its
folder is removed. Runs hourly (the actor agent.community_sync); no token is needed (GITHUB_TOKEN is used when set).
"""

import json
from typing import Any, Final, TypedDict

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.preview_token import canonical_json
from api.agent.skills.community_approved import community_body_sha
from api.agent.skills.community_repo import (
  COMMUNITY_DIR,
  COMMUNITY_REPO,
  BrokenCommunitySkill,
  ParsedCommunitySkill,
  community_repo_url,
  parse_community_skill_md,
)
from api.agent.skills.community_review import publish_submission
from api.common import fetch as fetch_module
from api.common.abort import AbortSignal
from api.common.zod import js_length
from api.reconciliation import db
from api.settings import settings


class SkippedFolder(TypedDict):
  slug: str
  error: str


class CommunitySyncResult(TypedDict):
  published: list[str]
  updated: list[str]
  deactivated: list[str]
  # Submissions from the app that are now published.
  linked: list[str]
  # Merged texts no reviewer approved yet: stored, not exposed, listed for review.
  pending: list[str]
  # Withdrawn by their author but still in the repository: kept hidden, listed for removal.
  withdrawn: list[str]
  # Folders that could not be read, with why: they are skipped, not half-published.
  skipped: list[SkippedFolder]


# How long one GitHub request may take: a request GitHub never answers must not hold the hourly run.
GITHUB_FETCH_TIMEOUT_MS: Final = 10_000
_USER_AGENT: Final = "fortknox-community-sync"


async def _get(url: str, headers: dict[str, str]) -> httpx.Response:
  response = await fetch_module.fetch(url, {"headers": {"User-Agent": _USER_AGENT, **headers}, "signal": AbortSignal.timeout(GITHUB_FETCH_TIMEOUT_MS)})
  await response.aread()
  return response


async def _list_folders() -> list[str]:
  """The folders under community/ on main. Every failure raises, a 404 included: a moved or renamed repository and a token
  without access answer 404 too, and an empty listing would switch off every published item."""
  token = settings.GITHUB_TOKEN.strip()
  headers = {"Accept": "application/vnd.github+json", **({"Authorization": f"Bearer {token}"} if token else {})}
  response = await _get(f"https://api.github.com/repos/{COMMUNITY_REPO}/contents/{COMMUNITY_DIR}?ref=main", headers)
  if not response.is_success:
    raise RuntimeError(f"GitHub listing failed: {response.status_code}")
  return sorted(entry["name"] for entry in response.json() if entry["type"] == "dir")


async def _read_skill(slug: str) -> str | None:
  response = await _get(f"https://raw.githubusercontent.com/{COMMUNITY_REPO}/main/{COMMUNITY_DIR}/{slug}/SKILL.md", {})
  if response.status_code == 404:
    return None
  if not response.is_success:
    raise RuntimeError(f"GitHub read failed for {slug}: {response.status_code}")
  return response.content.decode("utf-8-sig", "replace")


async def _read_items(skipped: list[SkippedFolder]) -> list[ParsedCommunitySkill]:
  items: list[ParsedCommunitySkill] = []
  for slug in await _list_folders():
    text = await _read_skill(slug)
    if text is None:
      skipped.append({"slug": slug, "error": "no SKILL.md"})
      continue
    try:
      items.append(parse_community_skill_md(slug, text))
    except BrokenCommunitySkill as broken:
      skipped.append({"slug": slug, "error": str(broken)})
  return items


async def _approved_by_submission(session: AsyncSession, submission_ids: list[str]) -> dict[str, str]:
  """What the reviewer approved when opening each submission as a pull request, while it is still shared: an item back in
  private is no longer approved."""
  rows = await db.rows(
    session,
    """
    SELECT id, approved_body_sha FROM company_skills
     WHERE id = ANY (CAST(:ids AS uuid[])) AND approved_body_sha <> '' AND share_status IN ('submitted', 'published')
    """,
    {"ids": submission_ids},
  )
  return {row["id"]: row["approved_body_sha"] for row in rows}


def _signals(item: ParsedCommunitySkill, approved_sha: str | None, withdrawn_at: str | None) -> dict[str, Any]:
  return {
    "kind": item.kind,
    "author": item.author,
    "industries": item.industries,
    "source": community_repo_url(item.slug),
    "submission": item.submission_id,
    "approved_sha": approved_sha,
    **({"withdrawn_at": withdrawn_at} if withdrawn_at else {}),
  }


async def _store(session: AsyncSession, item: ParsedCommunitySkill, signals: dict[str, Any], *, approved: bool) -> None:
  """Stored either way, exposed to AIs only once approved. The version counts the texts."""
  await db.execute(
    session,
    """
    INSERT INTO agent_atom_registry AS atom (
      id, tier, title, description, body, body_path, trigger_signals, estimated_tokens, sni_prefixes, parent_atom_id, schema_version,
      version, is_active, mcp_exposed, reviewed_at, updated_at
    ) VALUES (
      :id, 'community', :title, :description, :body, :body_path, CAST(:signals AS jsonb), :tokens, '{}', NULL, 1,
      1, true, :approved, CASE WHEN :approved THEN now() END, now()
    )
    ON CONFLICT (id) DO UPDATE SET
      tier = EXCLUDED.tier, title = EXCLUDED.title, description = EXCLUDED.description, body = EXCLUDED.body, body_path = EXCLUDED.body_path,
      trigger_signals = EXCLUDED.trigger_signals, estimated_tokens = EXCLUDED.estimated_tokens, sni_prefixes = EXCLUDED.sni_prefixes,
      parent_atom_id = NULL, schema_version = EXCLUDED.schema_version,
      version = atom.version + CASE WHEN atom.body IS NOT DISTINCT FROM EXCLUDED.body THEN 0 ELSE 1 END,
      is_active = true, mcp_exposed = EXCLUDED.mcp_exposed, reviewed_at = coalesce(atom.reviewed_at, EXCLUDED.reviewed_at), updated_at = now()
    """,
    {
      "id": f"community/{item.slug}",
      "title": item.title,
      "description": item.description,
      "body": item.body,
      "body_path": f"{COMMUNITY_REPO}/{COMMUNITY_DIR}/{item.slug}/SKILL.md",
      "signals": json.dumps(signals, ensure_ascii=False),
      "tokens": -(-js_length(item.body) // 4),
      "approved": approved,
    },
  )


async def sync_community_from_repo(session: AsyncSession) -> CommunitySyncResult:
  result: CommunitySyncResult = {"published": [], "updated": [], "deactivated": [], "linked": [], "pending": [], "withdrawn": [], "skipped": []}
  items = await _read_items(result["skipped"])
  existing = {
    row["id"]: row
    for row in await db.rows(
      session,
      """
      SELECT id, body, is_active, mcp_exposed, title, description, trigger_signals FROM agent_atom_registry
       WHERE tier = 'community' AND parent_atom_id IS NULL ORDER BY id
      """,
    )
  }
  approvals = await _approved_by_submission(session, [item.submission_id for item in items if item.submission_id])

  for item in items:
    id_ = f"community/{item.slug}"
    before = existing.get(id_)
    stored = (before["trigger_signals"] or {}) if before else {}
    sha = community_body_sha(item.body)
    withdrawn_at = stored["withdrawn_at"] if isinstance(stored.get("withdrawn_at"), str) else None
    previously_approved = stored["approved_sha"] if isinstance(stored.get("approved_sha"), str) else None
    approved = not withdrawn_at and sha in (previously_approved, approvals.get((item.submission_id or "").lower()))
    signals = _signals(item, None if withdrawn_at else sha if approved else previously_approved, withdrawn_at)
    unchanged = (
      before is not None
      and before["is_active"]
      and before["mcp_exposed"] == approved
      and (before["body"], before["title"], before["description"]) == (item.body, item.title, item.description)
      # Structural: jsonb hands keys back in its own order.
      and canonical_json(stored) == canonical_json(signals)
    )
    if withdrawn_at:
      result["withdrawn"].append(id_)
    elif not approved:
      result["pending"].append(id_)
    if not unchanged:
      await _store(session, item, signals, approved=approved)
      if approved:
        result["updated" if before else "published"].append(id_)
    if approved and item.submission_id and await publish_submission(session, item.submission_id, item.slug):
      result["linked"].append(item.submission_id)

  # Removed from the repository: off here too. The row stays for the votes and history. A folder that failed to read keeps what
  # was published before: a broken edit is not an unpublish.
  live = {f"community/{slug}" for slug in (*(item.slug for item in items), *(folder["slug"] for folder in result["skipped"]))}
  gone = [id_ for id_, row in existing.items() if row["is_active"] and id_ not in live]
  if gone:
    await db.execute(session, "UPDATE agent_atom_registry SET is_active = false, mcp_exposed = false, updated_at = now() WHERE id = ANY (:ids)", {"ids": gone})
    result["deactivated"] = gone
  return result
