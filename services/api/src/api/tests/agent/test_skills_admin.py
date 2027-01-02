"""Port of scripts/__tests__/skills-admin.test.ts on stored submissions, with `gh` faked. The command line's own checks run through
Typer."""

import base64
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from api.cli.agent import app, skills_admin
from api.cli.agent.skills_admin import ReviewError, mark_reviewed, prepare, record_pr, record_published, reviewer_dsn, reviewer_session, set_active
from api.reconciliation import db
from api.tests.agent.conftest import insert_row
from api.tests.fixtures.database import get_database_url
from api.tests.fixtures.pg import Seeded
from api.tests.integrity.knowledge_rows import insert_atom
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession
from typer.testing import CliRunner

SLUG = "review-workflow"
BODY = "Explain the evidence. Stage changes for approval."
BODY_HASH = hashlib.sha256(BODY.encode()).hexdigest()
DAY = "2026-09-17"
NAME, DESCRIPTION, AUTHOR = "Review workflow", "Explain scoped proposals.", "public-author"
ENTRY = {"author": AUTHOR, "submissionHash": BODY_HASH, "title": NAME, "description": DESCRIPTION, "mcp_exposed": True, "reviewedAt": DAY}
FILES = [{"path": f"registry/skills/{SLUG}/SKILL.md"}, {"path": f"registry/entries/{SLUG}.mdx"}]
MERGED = {"state": "MERGED", "mergeCommit": {"oid": "commit"}, "files": FILES}
MIDNIGHT = datetime(2026, 9, 17, tzinfo=UTC)


class Gh:
  """Answers `gh` in turn and keeps what it was asked."""

  def __init__(self) -> None:
    self.answers: list[str] = []
    self.asked: list[tuple[str, ...]] = []

  def __call__(self, *arguments: str) -> str:
    self.asked.append(arguments)
    return self.answers.pop(0)

  def merged(self, body: str = BODY, **entry: Any) -> None:
    files = (body, f"---\n{yaml.safe_dump({**ENTRY, **entry})}---\n\nPublic summary.\n")
    self.answers = [json.dumps(MERGED), *(json.dumps({"content": base64.encodebytes(file.encode()).decode()}) for file in files)]


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> Gh:
  fake = Gh()
  monkeypatch.setattr(skills_admin, "gh", fake)
  return fake


async def submit(session: AsyncSession, tenant: Seeded, **values: Any) -> str:
  columns = {"name": NAME, "description": DESCRIPTION, "body": BODY, "author_handle": AUTHOR, **values}
  return await insert_row(
    session,
    "company_skills",
    company_id=tenant.company_id,
    created_by=tenant.user_id,
    share_status="submitted",
    share_confirmed_at=datetime(2026, 9, 17, 8, tzinfo=UTC),
    **columns,
  )


async def stored(session: AsyncSession, submission: str) -> dict[str, Any]:
  sql = "SELECT share_status, published_atom_id, reviewed_at = :day AS reviewed, review_url FROM company_skills WHERE id = CAST(:id AS uuid)"
  return (await db.rows(session, sql, {"id": submission, "day": MIDNIGHT}))[0]


async def deployed(session: AsyncSession, body: str = BODY) -> None:
  await insert_atom(session, f"community/{SLUG}", "community", NAME, DESCRIPTION, body=body)
  await session.execute(text("UPDATE agent_atom_registry SET reviewed_at = :at WHERE id = :id"), {"at": MIDNIGHT, "id": f"community/{SLUG}"})


class TestTheReviewersDatabase:
  def test_requires_explicit_matching_credentials_and_specific_write_approval(self, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(skills_admin, "reviewer_session", opened.append)
    env = {"SKILLS_DATABASE_URL": "postgresql://reviewer:hemligt@db.example/fortknox"}

    def run(*arguments: str, env: dict[str, str | None]) -> str:
      result = CliRunner().invoke(app, ["skills-admin", *arguments], env=env)
      assert result.exit_code == 1
      return result.output

    for database, given in (("other.example/fortknox", env), ("db.example/other", env), ("db.example/fortknox", {"SKILLS_DATABASE_URL": None})):
      output = run("list", "--database", database, env=dict(given))
      assert "matching --database" in output
      assert "hemligt" not in output
    here = ("--database", "db.example/fortknox")
    submission = ("--id", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    for command in (
      ("disable", "--slug", "community/test"),
      ("enable", "--slug", "community/test"),
      ("reviewed", "--slug", "horizontal/test", "--date", DAY, "--review-confirmed"),
      ("record-pr", *submission, "--pr", "1"),
      ("published", *submission, "--pr", "1", "--slug", SLUG),
    ):
      assert "production write approval" in run(*command, *here, env=dict(env))
    assert "review confirmation" in run("reviewed", "--slug", "horizontal/test", "--date", DAY, *here, env=dict(env))
    assert "review confirmation" in run("prepare", *submission, "--slug", SLUG, "--reviewed-at", DAY, *here, env=dict(env))
    assert opened == []

  def test_connects_with_the_named_url_only(self) -> None:
    env = {"SKILLS_DATABASE_URL": "postgresql://reviewer:hemligt@db.example:6543/fortknox"}
    assert reviewer_dsn(env, "db.example/fortknox") == "postgresql+asyncpg://reviewer:hemligt@db.example:6543/fortknox"

  def test_has_no_withdraw_command(self) -> None:
    """The author's withdrawal hides the text in the database."""
    result = CliRunner().invoke(app, ["skills-admin", "withdraw", "--database", "a/b"])
    assert result.exit_code == 2
    assert "No such command" in result.output


@pytest.mark.asyncio
async def test_a_command_runs_as_the_system_in_the_named_database(worker_id: str) -> None:
  async with reviewer_session(get_database_url(worker_id)) as session:
    row = (await db.rows(session, "SELECT current_database() AS name, current_setting('app.actor_type', true) AS actor"))[0]
  assert row == {"name": make_url(get_database_url(worker_id)).database, "actor": "system"}


@pytest.mark.asyncio
class TestPrepare:
  async def test_exports_only_reviewed_public_fields_never_tenant_or_user_identifiers(
    self, session: AsyncSession, tenant: Seeded, gh: Gh, tmp_path: Path
  ) -> None:
    submission = await submit(session, tenant)
    await prepare(session, submission, SLUG, DAY, tmp_path)
    written = {path.relative_to(tmp_path).as_posix(): path.read_text() for path in tmp_path.rglob("*") if path.is_file()}
    assert sorted(written) == ["registry/authors/public-author.mdx", f"registry/entries/{SLUG}.mdx", f"registry/skills/{SLUG}/SKILL.md"]
    assert written[f"registry/skills/{SLUG}/SKILL.md"] == BODY
    entry = yaml.safe_load(written[f"registry/entries/{SLUG}.mdx"].split("---")[1])
    assert {key: entry[key] for key in ENTRY} == ENTRY
    assert entry["personas"] == ["finance", "byra"]
    content = "\n".join(written.values())
    assert not any(str(private) in content for private in (submission, tenant.company_id, tenant.user_id))
    assert (await stored(session, submission))["share_status"] == "submitted"
    assert gh.asked == []
    # Never over an existing file.
    with pytest.raises(FileExistsError):
      await prepare(session, submission, SLUG, DAY, tmp_path)

  async def test_keeps_an_existing_author_profile(self, session: AsyncSession, tenant: Seeded, tmp_path: Path) -> None:
    profile = tmp_path / "registry/authors/public-author.mdx"
    profile.parent.mkdir(parents=True)
    profile.write_text("mine")
    await prepare(session, await submit(session, tenant), SLUG, DAY, tmp_path)
    assert profile.read_text() == "mine"

  async def test_rejects_changed_submitted_text_before_any_public_file_is_written(self, session: AsyncSession, tenant: Seeded, tmp_path: Path) -> None:
    submission = await submit(session, tenant)
    await session.execute(text("UPDATE company_skills SET body = 'Changed after consent' WHERE id = CAST(:id AS uuid)"), {"id": submission})
    with pytest.raises(ReviewError, match="frozen submission"):
      await prepare(session, submission, SLUG, DAY, tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
class TestPublication:
  async def test_records_the_pull_request_of_a_pending_submission(self, session: AsyncSession, tenant: Seeded, gh: Gh) -> None:
    submission = await submit(session, tenant)
    gh.answers = ['{"number":123}']
    await record_pr(session, submission, 123)
    assert gh.asked == [("pr", "view", "123", "--repo", "simonri/fortknox", "--json", "number")]
    assert (await stored(session, submission))["review_url"] == "https://github.com/simonri/fortknox/pull/123"
    await session.execute(text("UPDATE company_skills SET share_status = 'private' WHERE id = CAST(:id AS uuid)"), {"id": submission})
    with pytest.raises(ReviewError, match="no longer pending"):
      await record_pr(session, submission, 123)

  async def test_does_not_report_an_open_pull_request_as_published(self, session: AsyncSession, tenant: Seeded, gh: Gh) -> None:
    submission = await submit(session, tenant)
    await deployed(session)
    for answer in ({"state": "OPEN", "mergeCommit": None, "files": []}, {**MERGED, "state": "OPEN"}, {**MERGED, "files": FILES[:1]}):
      gh.answers = [json.dumps(answer)]
      with pytest.raises(ReviewError, match="not merged"):
        await record_published(session, submission, SLUG, 123)
    assert (await stored(session, submission))["share_status"] == "submitted"

  async def test_requires_merged_attribution_and_the_deployed_body_before_marking_published(self, session: AsyncSession, tenant: Seeded, gh: Gh) -> None:
    submission = await submit(session, tenant)

    async def refused(match: str) -> None:
      with pytest.raises(ReviewError, match=match):
        await record_published(session, submission, SLUG, 123)
      assert (await stored(session, submission))["share_status"] == "submitted"

    gh.merged(body="Another text")
    await refused("Merged body differs")
    for changed in ({"author": "someone"}, {"submissionHash": "x"}, {"title": "x"}, {"description": "x"}, {"mcp_exposed": False}):
      gh.merged(**changed)
      await refused("attribution differs")
    gh.merged()
    await refused("not yet deployed")
    await deployed(session, body="An older text")
    gh.merged()
    await refused("not yet deployed")
    await session.execute(text("UPDATE agent_atom_registry SET body = :b WHERE id = :id"), {"b": BODY, "id": f"community/{SLUG}"})
    gh.merged(reviewedAt="2026-09-18")
    await refused("not yet deployed")

    gh.merged()
    await record_published(session, submission, SLUG, 123)
    assert await stored(session, submission) == {
      "share_status": "published",
      "published_atom_id": f"community/{SLUG}",
      "reviewed": True,
      "review_url": "https://github.com/simonri/fortknox/pull/123",
    }


@pytest.mark.asyncio
class TestTheRegistryRows:
  async def test_switches_a_row_off_and_on_and_records_a_review(self, session: AsyncSession) -> None:
    await insert_atom(session, "modifier/test", "modifier", "Test", "d")

    async def row() -> dict[str, Any]:
      return (await db.rows(session, "SELECT is_active, reviewed_at = :at AS reviewed FROM agent_atom_registry WHERE id = 'modifier/test'", {"at": MIDNIGHT}))[
        0
      ]

    await set_active(session, "modifier/test", active=False)
    assert await row() == {"is_active": False, "reviewed": None}
    await set_active(session, "modifier/test", active=True)
    await mark_reviewed(session, "modifier/test", DAY)
    assert await row() == {"is_active": True, "reviewed": True}

  async def test_refuses_an_unknown_row_and_a_review_date_on_a_community_item(self, session: AsyncSession) -> None:
    with pytest.raises(ReviewError, match="No such skill"):
      await set_active(session, "modifier/gone", active=True)
    with pytest.raises(ReviewError, match="not ongoing Fortknox review"):
      await mark_reviewed(session, "community/test", DAY)
    with pytest.raises(ValueError, match="Invalid ISO date"):
      await mark_reviewed(session, "modifier/test", "2026-02-30")
