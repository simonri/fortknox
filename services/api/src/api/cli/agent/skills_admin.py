"""The reviewer's tool for instructions submitted to the registry (port of scripts/skills-admin.ts).

The reviewer names the database twice: SKILLS_DATABASE_URL in the environment, and --database <host>/<name> on the command line,
which must match it. The API's own settings (FORTKNOX_POSTGRES_*, .env) are never used. Accounted recognised its production
project by a fixed id and asked for approval there; nothing in a Fortknox database's address says which one it is, so every
command that writes needs --production-write-approved.

There is no withdraw command: the author's "Dra tillbaka" hides a published text in the database itself.
"""

import base64
import hashlib
import json
import re
import subprocess
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, cast

import typer
import yaml
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.skills.validation import SkillBody
from api.cli.agent.atom_discovery import ENTRY_FRONTMATTER, RegistryLoader, iso_date
from api.common.yaml_text import yaml_string
from api.common.zod import parse
from api.reconciliation import db

# The repository the registry, the skill bodies and their seed revisions live in.
REPO: Final = "simonri/fortknox"
DATABASE_URL: Final = "SKILLS_DATABASE_URL"
_ATOM_ID = re.compile(r"(?:horizontal|vertical|modifier|community)/[a-z0-9/-]+", re.ASCII)
_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,99}", re.ASCII)


class ReviewError(Exception):
  pass


def reviewer_dsn(env: Mapping[str, str], database: str) -> str:
  """The asyncpg URL of the reviewer's database, when it is the one named on the command line."""
  try:
    url = make_url(env.get(DATABASE_URL, ""))
  except ArgumentError:
    url = None
  if url is None or not url.host or not url.database or f"{url.host}/{url.database}" != database:
    raise ReviewError(f"Explicit matching --database <host>/<name> and {DATABASE_URL} required")
  return url.set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)


@asynccontextmanager
async def reviewer_session(dsn: str) -> AsyncIterator[AsyncSession]:
  """One transaction as the system, committed when the command succeeds."""
  from api.common.db import DBContext, db_context
  from api.common.db.postgres import create_async_engine, create_async_sessionmaker

  engine = create_async_engine(dsn=dsn, application_name="skills-admin", pool_size=1, pool_recycle=-1)
  try:
    with db_context(DBContext(actor_type="system", actor_label="api.cli agent skills-admin")):
      async with create_async_sessionmaker(engine)() as session, session.begin():
        yield session
  finally:
    await engine.dispose()


def _sha(body: str) -> str:
  return hashlib.sha256(body.encode()).hexdigest()


def gh(*arguments: str) -> str:
  return subprocess.run(["gh", *arguments], capture_output=True, text=True, check=True).stdout


def _print_json(value: object) -> None:
  typer.echo(json.dumps(value, indent=2, ensure_ascii=False, default=str))


def valid_slug(slug: str) -> str:
  if not _SLUG.fullmatch(slug):
    raise ReviewError("Invalid --slug")
  return slug


# ── Reading ─────────────────────────────────────────────────────────────────────────────────────────────────────


async def list_submissions(session: AsyncSession) -> None:
  _print_json(
    await db.rows(
      session,
      """
      SELECT id, name, share_status, author_handle, submission_body_hash, published_atom_id, review_url, updated_at
        FROM company_skills WHERE share_status = 'submitted' ORDER BY updated_at LIMIT 100
      """,
    )
  )


async def _submission(session: AsyncSession, submission_id: str) -> dict[str, Any]:
  found = await db.rows(session, "SELECT * FROM company_skills WHERE id = CAST(:id AS uuid) AND atom_id IS NULL", {"id": submission_id})
  if not found:
    raise ReviewError("No such submission")
  return found[0]


async def show_submission(session: AsyncSession, submission_id: str) -> None:
  _print_json(await _submission(session, submission_id))


async def _pending(session: AsyncSession, submission_id: str) -> dict[str, Any]:
  row = await _submission(session, submission_id)
  if row["share_status"] != "submitted":
    raise ReviewError("Submission is no longer pending review")
  return row


async def _reviewable(session: AsyncSession, submission_id: str) -> tuple[dict[str, Any], str]:
  """A pending submission whose consent and frozen text hold, and its body."""
  row = await _pending(session, submission_id)
  if not row["share_confirmed_at"] or not row["author_handle"] or _sha(row["body"]) != row["submission_body_hash"]:
    raise ReviewError("Consent or frozen submission evidence is missing")
  return row, parse(SkillBody, row["body"])


async def _update_submission(session: AsyncSession, row: Mapping[str, Any], assignments: str, values: Mapping[str, Any]) -> None:
  """Written only while the submission is still the one that was read."""
  updated = await db.rows(
    session,
    f"""
    UPDATE company_skills SET {assignments}
     WHERE id = CAST(:id AS uuid) AND share_status = :status AND submission_body_hash = :hash RETURNING id
    """,
    {"id": row["id"], "status": row["share_status"], "hash": row["submission_body_hash"], **values},
  )
  if not updated:
    raise ReviewError("The submission changed during the review")


# ── The registry rows ───────────────────────────────────────────────────────────────────────────────────────────


async def _update_atom(session: AsyncSession, slug: str, assignment: str, value: object) -> str:
  if not _ATOM_ID.fullmatch(slug):
    raise ReviewError("Invalid --slug")
  updated = await db.rows(session, f"UPDATE agent_atom_registry SET {assignment} WHERE id = :id RETURNING id", {"id": slug, "value": value})
  if not updated:
    raise ReviewError(f"No such skill: {slug}")
  return updated[0]["id"]


async def set_active(session: AsyncSession, slug: str, *, active: bool) -> None:
  typer.echo(f"{'enable' if active else 'disable'}: {await _update_atom(session, slug, 'is_active = :value', active)}")


async def mark_reviewed(session: AsyncSession, slug: str, day: str) -> None:
  if slug.startswith("community/"):
    raise ReviewError("Community review dates describe publication, not ongoing Fortknox review")
  typer.echo(f"reviewed: {await _update_atom(session, slug, 'reviewed_at = :value', _utc_midnight(day))}")


def _utc_midnight(day: str) -> datetime:
  return datetime.fromisoformat(iso_date(day)).replace(tzinfo=UTC)


# ── Publication ─────────────────────────────────────────────────────────────────────────────────────────────────


def _yaml_dump(values: Mapping[str, str | bool | list[str]]) -> str:
  lines: list[str] = []
  for key, value in values.items():
    if isinstance(value, list):
      lines += [f"{key}:", *(f"  - {yaml_string(item)}" for item in value)]
    else:
      lines.append(f"{key}: {('true' if value else 'false') if isinstance(value, bool) else yaml_string(value)}")
  return "\n".join(lines) + "\n"


def _write_new(path: Path, content: str) -> None:
  """Never over an existing file."""
  path.parent.mkdir(parents=True, exist_ok=True)
  with path.open("x", encoding="utf-8", newline="") as file:
    file.write(content)


async def prepare(session: AsyncSession, submission_id: str, slug: str, reviewed_at: str, root: Path) -> None:
  """Writes the registry files of a reviewed submission. No tenant or user identifier leaves the database."""
  row, body = await _reviewable(session, submission_id)
  day = iso_date(reviewed_at)
  body_path, entry_path = f"registry/skills/{slug}/SKILL.md", f"registry/entries/{slug}.mdx"
  author = row["author_handle"]
  entry: dict[str, str | bool | list[str]] = {
    "title": row["name"],
    "description": row["description"],
    "slug": slug,
    "kind": "skill",
    "author": author,
    "status": "live",
    "lang": "sv",
    "personas": ["finance", "byra"],
    "publishedAt": day,
    "updatedAt": day,
    "reviewedAt": day,
    "mcp_exposed": True,
    "submissionHash": row["submission_body_hash"],
    "repoUrl": f"https://github.com/{REPO}/tree/master/registry/skills/{slug}",
  }
  _write_new(root / body_path, body)
  _write_new(root / entry_path, f"---\n{_yaml_dump(entry)}---\n\n{row['description']}\n")
  profile = {"handle": author, "name": author, "kind": "community"}
  try:
    _write_new(root / "registry" / "authors" / f"{author}.mdx", f"---\n{_yaml_dump(profile)}---\n\nCommunity contributor.\n")
  except FileExistsError:
    pass
  typer.echo(f"Prepared {entry_path} and {body_path}. Run `agent generate-skill-bodies` and the compliance review before opening a PR. No PR was opened.")


def _review_url(number: int) -> str:
  return f"https://github.com/{REPO}/pull/{number}"


async def record_pr(session: AsyncSession, submission_id: str, number: int) -> None:
  row = await _pending(session, submission_id)
  gh("pr", "view", str(number), "--repo", REPO, "--json", "number")
  await _update_submission(session, row, "review_url = :url", {"url": _review_url(number)})


def _merged_file(path: str, commit: str) -> str:
  content = json.loads(gh("api", f"repos/{REPO}/contents/{path}?ref={commit}"))["content"]
  return base64.b64decode(content).decode()


async def record_published(session: AsyncSession, submission_id: str, slug: str, number: int) -> None:
  """Marks a submission published once the merged files, their attribution and the deployed row are what was submitted."""
  row, body = await _reviewable(session, submission_id)
  body_path, entry_path, atom_id = f"registry/skills/{slug}/SKILL.md", f"registry/entries/{slug}.mdx", f"community/{slug}"

  pr = json.loads(gh("pr", "view", str(number), "--repo", REPO, "--json", "state,mergeCommit,files"))
  commit = (pr["mergeCommit"] or {}).get("oid")
  if pr["state"] != "MERGED" or not commit or not {body_path, entry_path} <= {file["path"] for file in pr["files"]}:
    raise ReviewError("The skill publication PR is not merged")
  if _sha(_merged_file(body_path, commit)) != _sha(body):
    raise ReviewError("Merged body differs from the frozen submission")
  frontmatter = ENTRY_FRONTMATTER.match(_merged_file(entry_path, commit))
  entry = cast(dict[str, Any], (yaml.load(frontmatter[1], Loader=RegistryLoader) if frontmatter else None) or {})
  expected = {
    "author": row["author_handle"],
    "submissionHash": row["submission_body_hash"],
    "title": row["name"],
    "description": row["description"],
    "mcp_exposed": True,
  }
  if any(entry.get(key) != value for key, value in expected.items()):
    raise ReviewError("Merged registry attribution differs from the frozen submission")

  reviewed_at = _utc_midnight(entry.get("reviewedAt", ""))
  atoms = await db.rows(
    session,
    "SELECT body, reviewed_at IS NOT DISTINCT FROM :reviewed_at AS same_date FROM agent_atom_registry WHERE id = :id AND is_active AND mcp_exposed",
    {"id": atom_id, "reviewed_at": reviewed_at},
  )
  if not atoms or not atoms[0]["same_date"] or _sha(atoms[0]["body"] or "") != _sha(body):
    raise ReviewError("Merged skill is not yet deployed in this registry")
  await _update_submission(
    session,
    row,
    "share_status = 'published', published_atom_id = :atom_id, reviewed_at = :reviewed_at, review_url = :url",
    {"atom_id": atom_id, "reviewed_at": reviewed_at, "url": _review_url(number)},
  )
  typer.echo("Publication verified and recorded.")
