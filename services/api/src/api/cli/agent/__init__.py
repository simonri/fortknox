"""agent's scripts (agent.script.01).

uv run python -m api.cli agent generate-skill-bodies            # the seed revision, after editing an atom's SKILL.md
uv run python -m api.cli agent generate-skill-bodies --check    # exit 1 when a skill changed without one
uv run python -m api.cli agent skills-admin <command>           # review instructions submitted to the registry
uv run python -m api.cli agent smoke-ai-provider [receipt.pdf]  # is AI wired up?
uv run python -m api.cli agent smoke-ai [receipt.pdf]           # the chat loop's own requests, on Claude
uv run python -m api.cli agent sync-public-skills --target <checkout> [--check | --commit]  # the public skills mirror
uv run python -m api.cli agent backtest-categorize [N]          # replay booked expenses through the account selector
uv run python -m api.cli agent fit-categorize-calibration       # the calibration of the auto-booking confidence
"""

import asyncio
import os
import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

import typer
from sqlalchemy.ext.asyncio import AsyncSession

app = typer.Typer(no_args_is_help=True, help="Assistant tools (skill bodies, skill review, AI checks and evaluations).")
skills_admin_app = typer.Typer(no_args_is_help=True, help="Review instructions submitted to the registry. Never reads the API's settings or .env.")
app.add_typer(skills_admin_app, name="skills-admin")

# services/api/src/api/cli/agent/__init__.py
REPO_ROOT = Path(__file__).resolve().parents[6]


def _exit(code: int) -> None:
  if code:
    raise typer.Exit(code)


@app.command("generate-skill-bodies")
def generate_skill_bodies_command(
  check: Annotated[bool, typer.Option("--check", help="Write nothing; exit 1 when a skill changed without a regenerated seed.")] = False,
) -> None:
  """Write the Alembic revision that seeds agent_atom_registry with the skills that changed."""
  from api.cli.agent.skill_bodies import generate

  try:
    code = generate(REPO_ROOT, check=check)
  except ValueError as e:
    typer.echo(str(e), err=True)
    raise typer.Exit(1) from e
  _exit(code)


@app.command("smoke-ai-provider")
def smoke_ai_provider_command(
  file: Annotated[Path | None, typer.Argument(help="A PDF, JPEG, PNG, WebP, GIF or HTML file to read, as an uploaded receipt is.")] = None,
) -> None:
  """Call the configured AI backend once per job: text, a structured answer and, with a file, document extraction."""
  from api.cli.agent.smoke_ai_provider import smoke

  _exit(asyncio.run(smoke(file)))


@app.command("smoke-ai")
def smoke_ai_command(
  file: Annotated[Path | None, typer.Argument(help="A PDF, JPEG, PNG, WebP or GIF file to read, as an uploaded receipt is.")] = None,
) -> None:
  """Send the assistant's own requests to Claude: both models, a streamed turn with a tool, thinking with a cached prompt."""
  from api.cli.agent.smoke_ai import smoke

  _exit(asyncio.run(smoke(file)))


@app.command("sync-public-skills")
def sync_public_skills_command(
  target: Annotated[Path, typer.Option("--target", help="A checkout of the public repository, outside this one.")],
  check: Annotated[bool, typer.Option("--check", help="Write nothing; exit 1 when the mirror differs.")] = False,
  commit: Annotated[bool, typer.Option("--commit", help="Commit the changed files in the checkout. Never pushes.")] = False,
) -> None:
  """Write the Swedish accounting skills to a checkout of the public repository."""
  from api.cli.agent.public_skills import sync

  try:
    changed, code = sync(REPO_ROOT, target, check=check, commit=commit)
  except (ValueError, OSError, subprocess.CalledProcessError) as e:
    typer.echo(str(e), err=True)
    raise typer.Exit(1) from e
  typer.echo(f"{len(changed)} changed mirror files")
  _exit(code)


@app.command("backtest-categorize")
def backtest_categorize_command(
  count: Annotated[int, typer.Argument(metavar="[N]", min=1, help="How many booked transactions to replay, newest first.")] = 50,
  companies: Annotated[
    str,
    typer.Option(
      "--companies",
      envvar="BACKTEST_COMPANY_IDS",
      help="Comma-separated company ids, each with a written agreement covering evaluation runs. Unset: sandboxes",
    ),
  ] = "",
) -> None:
  """Replay booked expenses through the account selector and compare with what was booked. Read-only."""
  from api.cli.agent.categorize_eval import backtest, read_only_sessions

  try:
    company_ids = [str(UUID(part)) for raw in companies.split(",") if (part := raw.strip())]
  except ValueError as e:
    raise typer.BadParameter("must be comma-separated uuids", param_hint="BACKTEST_COMPANY_IDS") from e

  async def run() -> None:
    async with read_only_sessions("backtest-categorize") as sessions:
      await backtest(sessions, count, company_ids)

  asyncio.run(run())


@app.command("fit-categorize-calibration")
def fit_categorize_calibration_command() -> None:
  """Fit and report the auto-booking confidence calibration. Read-only."""
  from api.cli.agent.categorize_eval import calibration_report, read_only_sessions

  async def run() -> list[str]:
    async with read_only_sessions("fit-categorize-calibration") as sessions, sessions() as session:
      return await calibration_report(session)

  for line in asyncio.run(run()):
    typer.echo(line)


# ── skills-admin ────────────────────────────────────────────────────────────────────────────────────────────────

_Database = Annotated[str, typer.Option("--database", help="<host>/<name> of the database in SKILLS_DATABASE_URL, which must match it.")]
_Approved = Annotated[bool, typer.Option("--production-write-approved", help="This write to this database was approved.")]
_Reviewed = Annotated[bool, typer.Option("--review-confirmed", help="A person reviewed the text.")]
_Id = Annotated[UUID, typer.Option("--id", help="The submission.")]
_Slug = Annotated[str, typer.Option("--slug", help="The folder name under registry/skills.")]
_AtomId = Annotated[str, typer.Option("--slug", help="The registry row, e.g. community/review-workflow.")]
_Pr = Annotated[int, typer.Option("--pr", min=1, help="The pull request number.")]


def _review(database: str, work: Callable[[AsyncSession], Awaitable[Any]], *, write_approved: bool | None = None) -> None:
  """Runs one command in the reviewer's database. `write_approved` is None for a command that only reads."""
  from pydantic import ValidationError
  from sqlalchemy.exc import SQLAlchemyError

  from api.cli.agent.skills_admin import ReviewError, reviewer_dsn, reviewer_session

  async def run() -> None:
    dsn = reviewer_dsn(os.environ, database)
    if write_approved is False:
      raise ReviewError("Specific production write approval required")
    async with reviewer_session(dsn) as session:
      await work(session)

  try:
    asyncio.run(run())
  except (ReviewError, ValueError, ValidationError, OSError, SQLAlchemyError, subprocess.CalledProcessError) as e:
    typer.echo(str(e), err=True)
    raise typer.Exit(1) from e


def _confirmed(review_confirmed: bool) -> None:
  if not review_confirmed:
    typer.echo("Human privacy and accounting review confirmation required", err=True)
    raise typer.Exit(1)


@skills_admin_app.command("list")
def list_command(database: _Database) -> None:
  """The submissions waiting for review."""
  from api.cli.agent import skills_admin

  _review(database, skills_admin.list_submissions)


@skills_admin_app.command("show")
def show_command(database: _Database, submission: _Id) -> None:
  """One submission, whole."""
  from api.cli.agent import skills_admin

  _review(database, lambda session: skills_admin.show_submission(session, str(submission)))


@skills_admin_app.command("prepare")
def prepare_command(
  database: _Database,
  submission: _Id,
  slug: _Slug,
  reviewed_at: Annotated[str, typer.Option("--reviewed-at", help="YYYY-MM-DD")],
  review_confirmed: _Reviewed = False,
) -> None:
  """Write a reviewed submission's registry files into this checkout. Opens no pull request."""
  from api.cli.agent import skills_admin

  _confirmed(review_confirmed)
  _review(database, lambda session: skills_admin.prepare(session, str(submission), skills_admin.valid_slug(slug), reviewed_at, REPO_ROOT))


@skills_admin_app.command("record-pr")
def record_pr_command(database: _Database, submission: _Id, pr: _Pr, production_write_approved: _Approved = False) -> None:
  """Record the pull request that publishes a submission."""
  from api.cli.agent import skills_admin

  _review(database, lambda session: skills_admin.record_pr(session, str(submission), pr), write_approved=production_write_approved)


@skills_admin_app.command("published")
def published_command(database: _Database, submission: _Id, slug: _Slug, pr: _Pr, production_write_approved: _Approved = False) -> None:
  """Verify the merged files and the deployed row, then mark the submission published."""
  from api.cli.agent import skills_admin

  _review(
    database,
    lambda session: skills_admin.record_published(session, str(submission), skills_admin.valid_slug(slug), pr),
    write_approved=production_write_approved,
  )


@skills_admin_app.command("disable")
def disable_command(database: _Database, slug: _AtomId, production_write_approved: _Approved = False) -> None:
  """Switch a registry row off."""
  from api.cli.agent import skills_admin

  _review(database, lambda session: skills_admin.set_active(session, slug, active=False), write_approved=production_write_approved)


@skills_admin_app.command("enable")
def enable_command(database: _Database, slug: _AtomId, production_write_approved: _Approved = False) -> None:
  """Switch a registry row on."""
  from api.cli.agent import skills_admin

  _review(database, lambda session: skills_admin.set_active(session, slug, active=True), write_approved=production_write_approved)


@skills_admin_app.command("reviewed")
def reviewed_command(
  database: _Database,
  slug: _AtomId,
  date: Annotated[str, typer.Option("--date", help="YYYY-MM-DD")],
  review_confirmed: _Reviewed = False,
  production_write_approved: _Approved = False,
) -> None:
  """Record the date a shipped skill was last reviewed."""
  from api.cli.agent import skills_admin

  _confirmed(review_confirmed)
  _review(database, lambda session: skills_admin.mark_reviewed(session, slug, date), write_approved=production_write_approved)
