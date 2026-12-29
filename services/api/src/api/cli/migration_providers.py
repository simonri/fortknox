"""migration_providers' operator commands.

  uv run python -m api.cli migration-providers support-reset-company --company-id <uuid> --owner-id <uuid> \\
    --name <display name> --case <reference> --actor <name> --reason <text> \\
    [--commit --confirm-url postgresql://<user>@<host>:<port>/<db>]

Accounted's support ran support_reset_company_for_migration (migration 20261104012126) in SQL as the service role; this
command is that operator path. The logic lives in api.migration_providers.company_reset.
"""

import asyncio
import json
from typing import TYPE_CHECKING, Annotated
from uuid import UUID

import typer

if TYPE_CHECKING:
  from sqlalchemy.ext.asyncio import AsyncSession

app = typer.Typer(no_args_is_help=True, help="Provider migration tools (the support-run migration reset).")


def _err(message: str) -> None:
  typer.echo(message, err=True)


# Click runs a callback-less group with one command as that command; the callback keeps `migration-providers <command>`.
@app.callback()
def _migration_providers() -> None:
  """Provider migration tools (the support-run migration reset)."""


@app.command("support-reset-company")
def support_reset_company_command(
  company_id: Annotated[UUID, typer.Option("--company-id", help="The company whose first migration went wrong.")],
  owner_id: Annotated[UUID, typer.Option("--owner-id", help="The company's owner; the reset runs as them.")],
  name: Annotated[str, typer.Option("--name", help="The company's exact display name.")],
  case: Annotated[str, typer.Option("--case", help="The support case, at least 3 characters.")],
  actor: Annotated[str, typer.Option("--actor", help="Who in support runs it, at least 2 characters.")],
  reason: Annotated[str, typer.Option("--reason", help="Why; with 'Support (<case>, <actor>): ' before it, 20 to 1000 characters.")],
  commit: Annotated[bool, typer.Option("--commit", help="Apply. Without it the run is a dry run.")] = False,
  confirm_url: Annotated[str | None, typer.Option("--confirm-url", help="With --commit: the target database, restated.")] = None,
) -> None:
  """Reset a company for a new migration past the owner's 90-day window or a locked year: archives it with every record
  it owns and creates its empty replacement. Every other blocker stands. Dry run unless --commit."""
  from api.bookkeeping.year_end_undo import target_label
  from api.settings import settings

  url = target_label(user=settings.POSTGRES_USER, host=settings.POSTGRES_HOST, port=settings.POSTGRES_PORT, database=settings.POSTGRES_DB)
  if commit and confirm_url != url:
    _err(f"--commit requires --confirm-url to exactly match the target database.\n  target:      {url}\n  confirm-url: {confirm_url or '(missing)'}")
    raise typer.Exit(1)
  typer.echo(f"Mode: {'COMMIT' if commit else 'dry-run'}   target: {url}")
  code = asyncio.run(_run(company_id, owner_id, name=name, case=case, actor=actor, reason=reason, commit=commit))
  if code:
    raise typer.Exit(code)


async def _run(company_id: UUID, owner_id: UUID, *, name: str, case: str, actor: str, reason: str, commit: bool) -> int:
  from api.common.db.postgres import create_async_engine, create_async_sessionmaker
  from api.settings import settings

  engine = create_async_engine(
    dsn=str(settings.get_postgres_dsn("asyncpg")),
    application_name=f"{settings.ENV.value}.script",
    pool_size=1,
    pool_recycle=settings.DATABASE_POOL_RECYCLE_SECONDS,
    command_timeout=settings.DATABASE_COMMAND_TIMEOUT_SECONDS,
  )
  try:
    async with create_async_sessionmaker(engine)() as session:
      return await reset(session, company_id, owner_id, name=name, case=case, actor=actor, reason=reason, commit=commit)
  finally:
    await engine.dispose()


async def reset(session: "AsyncSession", company_id: UUID, owner_id: UUID, *, name: str, case: str, actor: str, reason: str, commit: bool) -> int:
  """Run the reset and print its result; the exit code. Only a reset that went through under `commit` is kept."""
  from api.migration_providers.company_reset import support_reset_company_for_migration

  result = await support_reset_company_for_migration(session, company_id, owner_id, confirmed_name=name, case_ref=case, support_actor=actor, reason=reason)
  if result["ok"] and commit:
    await session.commit()
  else:
    await session.rollback()
  receipt = json.dumps(result, indent=2, ensure_ascii=False, default=str)
  if not result["ok"]:
    _err(f"REFUSED: {receipt}")
    return 1
  typer.echo(receipt)
  return 0
