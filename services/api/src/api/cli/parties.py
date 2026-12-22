"""parties' scripts: scripts/repair-customer-personal-number-in-org-number.ts. (Accounted deleted scripts/parties/*, the
resolver's shadow evaluations and their draws, at f55bc8614.)

  uv run python -m api.cli parties repair-customer-personal-number-in-org-number [--apply] [--company <uuid>]

The commands work on the database the API's settings point at (FORTKNOX_POSTGRES_*); Accounted's --env file flag is not
carried, so set the FORTKNOX_* variables for the run instead. The logic lives in api.customers.org_number_repair.
"""

import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Annotated
from uuid import UUID

import typer
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
  from api.customers.org_number_repair import OrgNumberRepairRun

ACTOR_LABEL = "script repair-customer-personal-number-in-org-number"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)

app = typer.Typer(no_args_is_help=True, help="Parties tools (the customer personnummer repair).")


def _err(message: str) -> None:
  typer.echo(message, err=True)


def _target() -> str:
  from api.settings import settings

  return f"{settings.POSTGRES_HOST}:{settings.POSTGRES_PORT}"


@asynccontextmanager
async def _session(application: str) -> AsyncIterator[AsyncSession]:
  from api.common.db.postgres import create_async_engine, create_async_sessionmaker
  from api.settings import settings

  engine = create_async_engine(
    dsn=str(settings.get_postgres_dsn("asyncpg")),
    application_name=f"{settings.ENV.value}.{application}",
    pool_size=1,
    pool_recycle=settings.DATABASE_POOL_RECYCLE_SECONDS,
    command_timeout=settings.DATABASE_COMMAND_TIMEOUT_SECONDS,
  )
  try:
    async with create_async_sessionmaker(engine)() as session:
      yield session
  finally:
    await engine.dispose()


# Click runs a callback-less group with one command as that command; the callback keeps `parties <command>`.
@app.callback()
def _parties() -> None:
  pass


@app.command("repair-customer-personal-number-in-org-number")
def repair_customer_personal_number_command(
  apply: Annotated[bool, typer.Option("--apply", help="Perform the writes. Without it the run is read-only.")] = False,
  company: Annotated[str | None, typer.Option("--company", help="Limit either mode to one company (uuid).")] = None,
) -> None:
  """One-off repair: move an individual customer's personnummer out of org_number into the encrypted personal_number,
  and clear org_number on the individuals that already have one stored. Dry run unless --apply.

  Prints counts only: no personnummer, ciphertext, customer id or company id. The per-row trace goes to audit_log. An
  operator decides when it runs; it is safe to re-run."""
  company_id: UUID | None = None
  if company is not None:
    if not _UUID.fullmatch(company):
      _err("--company must be a uuid")
      raise typer.Exit(1)
    company_id = UUID(company)
  # Needed in both modes: without the real key the dry run would call every stored value undecryptable, and the apply
  # would encrypt with a key production cannot read.
  if not encryption_key_configured():
    _err("Missing PERSONNUMMER_ENCRYPTION_KEY: set it in the deployment environment, or for this run.")
    raise typer.Exit(1)
  try:
    code = asyncio.run(_repair(apply=apply, company_id=company_id))
  except Exception as e:
    _err(str(e))
    raise typer.Exit(1) from e
  if code:
    raise typer.Exit(code)


def encryption_key_configured() -> bool:
  from api.salary.personnummer import _env_key

  return _env_key() != ""


async def _repair(*, apply: bool, company_id: UUID | None) -> int:
  from api.common.db import DBContext, db_context
  from api.customers.org_number_repair import repair_individual_org_numbers

  typer.echo(
    f"Target: {_target()}   mode: {'APPLY' if apply else 'DRY RUN (read-only)'}" + ("   scope: one company" if company_id else "   scope: all companies")
  )
  with db_context(DBContext(actor_type="system", actor_label=ACTOR_LABEL)):
    async with _session("repair-customer-personal-number") as session:
      try:
        run = await repair_individual_org_numbers(session, apply=apply, company_id=company_id, actor_label=ACTOR_LABEL, checkpoint=session.commit)
      finally:
        await session.rollback()
  return report_repair(run, apply=apply)


def report_repair(run: "OrgNumberRepairRun", *, apply: bool) -> int:
  """Prints the run's counts; the exit code."""
  typer.echo(f"Individuals with a non-blank org_number: {run.individuals}, in {run.companies} companies.")
  for action, count in run.counts.items():
    typer.echo(f"  {action:<26} {count}")
  if not apply:
    typer.echo("Dry run: nothing written. Re-run with --apply to write.")
    return 0
  if run.stopped == "audit_failed":
    _err(
      f"Stopped: the audit_log row for the last repaired customer failed ({run.audit_error}). "
      + f"written so far: {run.written}; that last one has no audit row. Nothing further was written."
    )
    return 1
  typer.echo(f"Done. written: {run.written}, changed underneath (skipped): {run.changed_underneath}, failed: {sum(run.failed.values())}")
  for code, count in run.failed.items():
    typer.echo(f"  failed with {code}: {count}")
  return 0
