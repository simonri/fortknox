"""bookkeeping's scripts (bookkeeping.script.01): scripts/undo-year-end-closing.ts and scripts/validate-packs.ts.

  uv run python -m api.cli bookkeeping validate-packs [--json]
  uv run python -m api.cli bookkeeping undo-year-end-closing --company-id <uuid> --period-id <uuid>
  uv run python -m api.cli bookkeeping undo-year-end-closing --company-id <uuid> --period-id <uuid> \\
    --user-id <uuid> --commit --confirm-url postgresql://<user>@<host>:<port>/<db>
  uv run python -m api.cli bookkeeping support-remove-undone-sie-import --company-id <uuid> --import-id <uuid> \\
    --reason <text> --actor <name> [--commit --confirm-url postgresql://<user>@<host>:<port>/<db>]

The logic lives in api.bookkeeping.year_end_undo and api.bookkeeping.pack_validation; these commands parse the flags,
print and pick the exit code as the TS scripts did.
"""

import asyncio
import json
from pathlib import Path
from typing import Annotated, Any

import typer

app = typer.Typer(no_args_is_help=True, help="Bookkeeping tools (konteringspaket gate, administrative year-end undo).")


@app.command("validate-packs")
def validate_packs_command(
  as_json: Annotated[bool, typer.Option("--json", help="Machine-readable summary.")] = False,
  root: Annotated[Path | None, typer.Option("--root", help="Directory holding packs/ (default: the repo root).")] = None,
) -> None:
  """CI gate for the konteringspaket catalogue: schema, slug/order uniqueness, BAS accounts, balance."""
  from api.bookkeeping.pack_validation import success_line, summary_json, validate_packs

  result = validate_packs(root)
  if as_json:
    typer.echo(json.dumps(summary_json(result), indent=2, ensure_ascii=False))
    raise typer.Exit(1 if result.failures else 0)

  if result.quarantined:
    typer.echo(f"\n! {len(result.quarantined)} known pre-existing problem(s), quarantined (see KNOWN_BROKEN):", err=True)
    for q in result.quarantined:
      typer.echo(f"  {q.file}\n      {q.message}", err=True)

  if result.failures:
    typer.echo(f"\n✗ Pack validation failed: {len(result.failures)} problem(s)\n", err=True)
    for f in result.failures:
      typer.echo(f"  {f.file}\n      {f.message}", err=True)
    typer.echo("\n  → schema and rationale: api/bookkeeping/packs.py", err=True)
    raise typer.Exit(1)

  typer.echo(success_line(result))


def _err(message: str) -> None:
  typer.echo(message, err=True)


@app.command("undo-year-end-closing")
def undo_year_end_closing_command(
  company_id: Annotated[str | None, typer.Option("--company-id")] = None,
  period_id: Annotated[str | None, typer.Option("--period-id")] = None,
  user_id: Annotated[str | None, typer.Option("--user-id", help="Attribute the stornos to this user (default: the company owner).")] = None,
  env_file: Annotated[Path | None, typer.Option("--env-file", help="Settings file of the target environment (default: the API's own).")] = None,
  commit: Annotated[bool, typer.Option("--commit", help="Apply. Without it the run is read-only.")] = False,
  confirm_url: Annotated[str | None, typer.Option("--confirm-url", help="With --commit: the target database, restated.")] = None,
) -> None:
  """Administrative undo of an executed year-end closing (bokslut): stornos the closing entry and the new year's IB and
  omföring, reopens the period and writes the audit_log row. Dry run unless --commit. Run against staging first."""
  from api.settings import Settings, settings

  target_settings = Settings(_env_file=env_file) if env_file is not None else settings  # type: ignore[call-arg]
  from api.bookkeeping.year_end_undo import target_label

  url = target_label(
    user=target_settings.POSTGRES_USER, host=target_settings.POSTGRES_HOST, port=target_settings.POSTGRES_PORT, database=target_settings.POSTGRES_DB
  )
  if not company_id or not period_id:
    _err("Usage: --company-id <uuid> --period-id <uuid> [--user-id <uuid>] [--env-file <path>] [--commit --confirm-url <database-url>]")
    raise typer.Exit(1)
  # A right-looking settings file can still point at the WRONG environment (e.g. a staging file against prod). For
  # mutations, the operator must restate the target so an accidental env swap fails loud.
  if commit and confirm_url != url:
    _err(f"--commit requires --confirm-url to exactly match the target database.\n  target:      {url}\n  confirm-url: {confirm_url or '(missing)'}")
    raise typer.Exit(1)

  code = asyncio.run(_run_undo(target_settings, url, company_id=company_id, period_id=period_id, user_id=user_id, commit=commit))
  if code:
    raise typer.Exit(code)


async def _run_undo(target_settings: Any, url: str, *, company_id: str, period_id: str, user_id: str | None, commit: bool) -> int:
  from api.bookkeeping.year_end_undo import UndoBlockedError, UndoOutput, UndoVerificationError, undo_year_end_closing
  from api.common.db.postgres import create_async_engine, create_async_sessionmaker

  typer.echo(f"Mode: {'COMMIT' if commit else 'dry-run'}   target: {url}")
  engine = create_async_engine(
    dsn=str(target_settings.get_postgres_dsn("asyncpg")),
    application_name=f"{target_settings.ENV.value}.script",
    pool_size=1,
    pool_recycle=target_settings.DATABASE_POOL_RECYCLE_SECONDS,
    command_timeout=target_settings.DATABASE_COMMAND_TIMEOUT_SECONDS,
  )
  out = UndoOutput(log=typer.echo, warn=_err)
  try:
    # undo_year_end_closing sets the session's database context (the service role's: a system actor, no user).
    async with create_async_sessionmaker(engine)() as session:
      try:
        await undo_year_end_closing(session, company_id=company_id, period_id=period_id, user_id=user_id, commit=commit, checkpoint=session.commit, out=out)
      except UndoBlockedError as e:
        _err(f"BLOCKED: {e}")
        return 1
      except UndoVerificationError as e:
        _err(f"VERIFICATION FAILED: inspect state manually {json.dumps(e.details, default=str)}")
        return 1
      except Exception as e:
        _err(f"FAILED: {e!r}")
        return 1
      finally:
        # A dry run commits nothing; a failed step leaves the earlier steps committed (resumable, as in the TS).
        await session.rollback()
  finally:
    await engine.dispose()
  return 0


@app.command("support-remove-undone-sie-import")
def support_remove_undone_sie_import_command(
  company_id: Annotated[str, typer.Option("--company-id")],
  import_id: Annotated[str, typer.Option("--import-id", help="The undone SIE import (sie_imports.id).")],
  reason: Annotated[str, typer.Option("--reason", help="Why, 10 to 1000 characters; kept in the receipt, the audit row and the gap explanations.")],
  actor: Annotated[str, typer.Option("--actor", help="Who in support runs it, 2 to 120 characters (actor label 'Support: <actor>').")],
  env_file: Annotated[Path | None, typer.Option("--env-file", help="Settings file of the target environment (default: the API's own).")] = None,
  commit: Annotated[bool, typer.Option("--commit", help="Apply. Without it the run is a dry run.")] = False,
  confirm_url: Annotated[str | None, typer.Option("--confirm-url", help="With --commit: the target database, restated.")] = None,
) -> None:
  """Support removal of an undone SIE import and its stornos (Accounted migration 20261120140000, crm#1954): renumbers
  the replacement import to its old-system numbers or explains the freed numbers as a gap, and prints the receipt.
  Dry run unless --commit. Accounted ran the SQL function as the service role; this command is that operator path."""
  from api.bookkeeping.year_end_undo import target_label
  from api.settings import Settings, settings

  target_settings = Settings(_env_file=env_file) if env_file is not None else settings  # type: ignore[call-arg]
  url = target_label(
    user=target_settings.POSTGRES_USER, host=target_settings.POSTGRES_HOST, port=target_settings.POSTGRES_PORT, database=target_settings.POSTGRES_DB
  )
  if commit and confirm_url != url:
    _err(f"--commit requires --confirm-url to exactly match the target database.\n  target:      {url}\n  confirm-url: {confirm_url or '(missing)'}")
    raise typer.Exit(1)
  code = asyncio.run(_run_sie_removal(target_settings, url, company_id=company_id, import_id=import_id, reason=reason, actor=actor, commit=commit))
  if code:
    raise typer.Exit(code)


async def _run_sie_removal(target_settings: Any, url: str, *, company_id: str, import_id: str, reason: str, actor: str, commit: bool) -> int:
  from api.bookkeeping import engine as bookkeeping_engine
  from api.bookkeeping.journal_rpc import RpcError
  from api.common.db.postgres import create_async_engine, create_async_sessionmaker

  typer.echo(f"Mode: {'COMMIT' if commit else 'dry-run'}   target: {url}")
  engine = create_async_engine(
    dsn=str(target_settings.get_postgres_dsn("asyncpg")),
    application_name=f"{target_settings.ENV.value}.script",
    pool_size=1,
    pool_recycle=target_settings.DATABASE_POOL_RECYCLE_SECONDS,
    command_timeout=target_settings.DATABASE_COMMAND_TIMEOUT_SECONDS,
  )
  try:
    async with create_async_sessionmaker(engine)() as session:
      try:
        receipt = await bookkeeping_engine.support_remove_undone_sie_import(session, company_id, import_id, reason, actor, dry_run=not commit)
      except RpcError as e:
        await session.rollback()
        _err(f"REFUSED: {e.message}")
        return 1
      if commit:
        await session.commit()
      else:
        await session.rollback()
      typer.echo(json.dumps(receipt, indent=2, ensure_ascii=False, default=str))
  finally:
    await engine.dispose()
  return 0
