"""The review of shared own items before anything is public (port of src/lib/agent-skills/community-review.ts): the reviewer
reads the exact SKILL.md that would be published, with a privacy screen, and either opens it as a pull request in
erp-mafia/accounted-skills (as themselves, from GitHub's editor) or sends it back with a reason. A merge publishes it
(api.agent.skills.community_sync).

Submissions belong to every company, so nothing here is scoped to one: the caller has checked the reviewer."""

from typing import Any, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.skills.community_approved import community_body_sha
from api.agent.skills.community_repo import (
  CommunitySubmission,
  PrivacyFinding,
  community_repo_url,
  community_slug,
  github_new_file_url,
  privacy_findings,
  public_body,
  to_community_skill_md,
)
from api.agent.skills.types import CommunityKind
from api.reconciliation import db


class ReviewSubmission(TypedDict):
  id: str
  title: str
  description: str
  kind: CommunityKind
  author: str
  submitted_at: str | None
  slug: str
  skill_md: str
  # GitHub's editor with the file filled in; None when too long for a URL (copy it instead).
  github_url: str | None
  privacy: list[PrivacyFinding]


class PendingItem(TypedDict):
  """A merged text no reviewer has approved: an edit made on GitHub, or a contribution straight from GitHub."""

  slug: str
  title: str
  description: str
  kind: CommunityKind
  author: str
  body: str
  # The fingerprint the reviewer approves: the page sends it back, so a text that changed since cannot be approved blind.
  sha: str
  source: str
  privacy: list[PrivacyFinding]


class WithdrawnItem(TypedDict):
  """Taken back by its author but still in the public repository: a person removes the folder."""

  slug: str
  title: str
  withdrawn_at: str
  # The folder on GitHub, to delete.
  source: str


def _review_submission(row: dict[str, Any], taken: set[str]) -> ReviewSubmission:
  """Takes a folder name nobody has: neither a published item nor another submission."""
  base = slug = community_slug(row["name"])
  n = 2
  while slug in taken:
    slug = f"{base}-{n}"
    n += 1
  taken.add(slug)
  skill_md = to_community_skill_md(
    CommunitySubmission(
      slug=slug, title=row["name"], description=row["description"], kind=row["kind"], author=row["author_handle"], body=row["body"], submission_id=row["id"]
    )
  )
  return {
    "id": row["id"],
    "title": row["name"],
    "description": row["description"],
    "kind": row["kind"],
    "author": row["author_handle"],
    "submitted_at": row["share_confirmed_at"],
    "slug": slug,
    "skill_md": skill_md,
    "github_url": github_new_file_url(slug, skill_md),
    # Screen what will be public, plus the name and description.
    "privacy": privacy_findings(f"{row['name']}\n{row['description']}\n{public_body(row['body'])}"),
  }


async def load_submissions_for_review(session: AsyncSession) -> list[ReviewSubmission]:
  """Every submitted item with the exact SKILL.md that would be published and its privacy screen."""
  rows = await db.rows(
    session,
    """
    SELECT id, name, description, body, kind, author_handle, share_confirmed_at FROM company_skills
     WHERE share_status = 'submitted' ORDER BY share_confirmed_at
    """,
  )
  atoms = await db.rows(session, "SELECT id FROM agent_atom_registry WHERE tier = 'community'")
  taken = {atom["id"].removeprefix("community/") for atom in atoms}
  return [_review_submission(row, taken) for row in rows]


async def send_back_submission(session: AsyncSession, submission_id: str, reason: str) -> bool:
  """Private again, with the reason shown to the author; False when it is not submitted."""
  row = await db.one(
    session,
    """
    UPDATE company_skills SET share_status = 'private', review_note = :reason
     WHERE id = CAST(:id AS uuid) AND share_status = 'submitted' RETURNING id
    """,
    {"id": submission_id, "reason": reason},
  )
  return row is not None


async def approve_submission(session: AsyncSession, submission_id: str) -> bool:
  """Records the reviewer's approval of a submission's exact SKILL.md, when they open it as a pull request. The hash is computed
  here from the file the server builds, never taken from the browser. False when it is not waiting."""
  submission = next((s for s in await load_submissions_for_review(session) if s["id"] == submission_id.lower()), None)
  if submission is None:
    return False
  row = await db.one(
    session,
    "UPDATE company_skills SET approved_body_sha = :sha WHERE id = CAST(:id AS uuid) AND share_status = 'submitted' RETURNING id",
    {"id": submission_id, "sha": community_body_sha(submission["skill_md"])},
  )
  return row is not None


def _text_signal(signals: Any, key: str) -> str | None:
  value = signals.get(key) if isinstance(signals, dict) else None
  return value if isinstance(value, str) else None


async def load_pending_items(session: AsyncSession) -> list[PendingItem]:
  """Merged texts no reviewer has approved. A withdrawn one is not waiting for approval: it waits for its folder to be removed
  (load_withdrawn_items)."""
  rows = await db.rows(
    session,
    """
    SELECT id, title, description, body, trigger_signals FROM agent_atom_registry
     WHERE tier = 'community' AND is_active AND NOT mcp_exposed AND parent_atom_id IS NULL AND body <> '' ORDER BY id
    """,
  )
  items: list[PendingItem] = []
  for row in rows:
    signals = row["trigger_signals"] or {}
    if _text_signal(signals, "withdrawn_at") is not None:
      continue
    slug = row["id"].removeprefix("community/")
    items.append(
      {
        "slug": slug,
        "title": row["title"],
        "description": row["description"],
        "kind": signals.get("kind") or "workflow",
        "author": _text_signal(signals, "author") or "",
        "body": row["body"],
        "sha": community_body_sha(row["body"]),
        "source": community_repo_url(slug),
        "privacy": privacy_findings(row["body"]),
      }
    )
  return items


async def load_withdrawn_items(session: AsyncSession) -> list[WithdrawnItem]:
  """Texts their authors withdrew that are still in the repository."""
  rows = await db.rows(
    session,
    """
    SELECT id, title, trigger_signals FROM agent_atom_registry
     WHERE tier = 'community' AND is_active AND parent_atom_id IS NULL AND trigger_signals->>'withdrawn_at' IS NOT NULL ORDER BY id
    """,
  )
  items: list[WithdrawnItem] = []
  for row in rows:
    withdrawn_at = _text_signal(row["trigger_signals"], "withdrawn_at")
    if withdrawn_at is not None:
      slug = row["id"].removeprefix("community/")
      items.append({"slug": slug, "title": row["title"], "withdrawn_at": withdrawn_at, "source": community_repo_url(slug)})
  return items


async def approve_pending_item(session: AsyncSession, slug: str, sha: str) -> bool:
  """ "Godkänn och publicera": exposes a merged text to every company's AI, if it is still the text the reviewer read (same
  fingerprint), and marks the submission it came from published. False when it changed or is not pending."""
  id_ = f"community/{slug}"
  atom = await db.one(
    session,
    """
    SELECT body, trigger_signals FROM agent_atom_registry
     WHERE id = :id AND tier = 'community' AND is_active AND NOT mcp_exposed
    """,
    {"id": id_},
  )
  if not atom or not atom["body"] or community_body_sha(atom["body"]) != sha or _text_signal(atom["trigger_signals"], "withdrawn_at") is not None:
    return False
  # Compare-and-set on the body: a sync that stored a newer text since the read must not be exposed by this approval.
  exposed = await db.one(
    session,
    """
    UPDATE agent_atom_registry
       SET mcp_exposed = true, reviewed_at = now(), updated_at = now(),
           trigger_signals = coalesce(trigger_signals, '{}'::jsonb) || jsonb_build_object('approved_sha', CAST(:sha AS text))
     WHERE id = :id AND body = :body AND NOT mcp_exposed RETURNING id
    """,
    {"id": id_, "body": atom["body"], "sha": sha},
  )
  if exposed is None:
    return False
  submission = _text_signal(atom["trigger_signals"], "submission")
  if submission is not None:
    await publish_submission(session, submission, slug)
  return True


async def publish_submission(session: AsyncSession, submission_id: str, slug: str) -> bool:
  """Marks the submission a live item came from published; False when it is not submitted."""
  row = await db.one(
    session,
    """
    UPDATE company_skills SET share_status = 'published', published_atom_id = :atom_id, reviewed_at = now(), review_url = :url
     WHERE id = CAST(:id AS uuid) AND share_status = 'submitted' RETURNING id
    """,
    {"id": submission_id, "atom_id": f"community/{slug}", "url": community_repo_url(slug)},
  )
  return row is not None
