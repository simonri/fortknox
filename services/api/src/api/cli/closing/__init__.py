"""closing's scripts (closing.script.01, closing.script.02): scripts/repair-result-appropriation.ts,
scripts/validate-ixbrl.mjs and scripts/sim/build.ts.

  # Preview every company, one company or one exact period. Read-only.
  uv run python -m api.cli closing repair-result-appropriation [--company-id <uuid> [--period-id <uuid>]]
  # Apply one reviewed period only.
  uv run python -m api.cli closing repair-result-appropriation --commit --company-id <uuid> --period-id <uuid> --user-id <uuid>

  uv run python -m api.cli closing validate-ixbrl path/to/arsredovisning.xhtml [--package <zip>] [--no-calc]

  # The simulated company, into a throwaway database on this machine (api.cli.closing.sim_build).
  uv run python -m api.cli closing sim-build [--reset] [--until 2024-06-30]

The repair works on the database the API's settings point at (FORTKNOX_POSTGRES_*). Run a reviewed dry run against
staging first: production writes require explicit approval for the exact company, period, amount and attribution. The
logic lives in api.closing.result_repair_sweep, api.cli.closing.validate_ixbrl and api.cli.closing.sim_build.
"""

import asyncio
from typing import Annotated

import typer

from api.cli.closing.validate_ixbrl import validate

app = typer.Typer(no_args_is_help=True, help="Closing tools (historical 2099 -> 2098 repair, iXBRL validation with Arelle, the simulated company).")

ACTOR_LABEL = "cli:repair-result-appropriation"


def _err(message: str) -> None:
  typer.echo(message, err=True)


def _value(param: typer.CallbackParam, value: str | None) -> str | None:
  # Click hands an option the next word even when that is a flag; `--user-id --commit` must not lose the --commit.
  if value is not None and value.startswith("--"):
    _err(f"{param.opts[0]} requires a value")
    raise typer.Exit(1)
  return value


@app.command("repair-result-appropriation")
def repair_result_appropriation_command(
  company_id: Annotated[str | None, typer.Option("--company-id", callback=_value, help="Only this company.")] = None,
  period_id: Annotated[str | None, typer.Option("--period-id", callback=_value, help="Only this fiscal period (with --company-id).")] = None,
  user_id: Annotated[str | None, typer.Option("--user-id", callback=_value, help="The company member the entry is attributed to.")] = None,
  commit: Annotated[bool, typer.Option("--commit", help="Post the one reviewed period. Without it the run is read-only.")] = False,
) -> None:
  """Conservative historical catch-up for the year-open result transfer (2099 -> 2098). Dry run unless --commit."""
  from api.bookkeeping.result_appropriation_repair import get_historical_result_repair_scope_error

  scope_error = get_historical_result_repair_scope_error(commit=commit, company_id=company_id, period_id=period_id, user_id=user_id)
  if scope_error:
    _err(scope_error)
    raise typer.Exit(1)
  try:
    code = asyncio.run(_repair(commit=commit, company_id=company_id, period_id=period_id, user_id=user_id))
  except Exception as e:
    _err(f"\nFATAL: {e}")
    raise typer.Exit(1) from e
  if code:
    raise typer.Exit(code)


async def _repair(*, commit: bool, company_id: str | None, period_id: str | None, user_id: str | None) -> int:
  from api.bookkeeping.year_end_undo import target_label
  from api.closing.result_repair_sweep import print_header, print_summary, sweep_historical_result_repairs
  from api.common.db import DBContext, db_context
  from api.common.db.postgres import create_async_engine, create_async_sessionmaker
  from api.settings import settings

  target = target_label(user=settings.POSTGRES_USER, host=settings.POSTGRES_HOST, port=settings.POSTGRES_PORT, database=settings.POSTGRES_DB)
  print_header(typer.echo, target=target, commit=commit, company_id=company_id, period_id=period_id, user_id=user_id)
  if commit:
    # registerScriptInitLoader(): without the event consumers the posting reaches no event_log row and no webhook.
    from api.common.init import ensure_initialized

    ensure_initialized()

  engine = create_async_engine(
    dsn=str(settings.get_postgres_dsn("asyncpg")),
    application_name=f"{settings.ENV.value}.repair-result-appropriation",
    pool_size=1,
    pool_recycle=settings.DATABASE_POOL_RECYCLE_SECONDS,
    command_timeout=settings.DATABASE_COMMAND_TIMEOUT_SECONDS,
  )
  try:
    # The service role's run: a system actor and no signed-in user; the entry carries --user-id itself.
    with db_context(DBContext(actor_type="system", actor_label=ACTOR_LABEL)):
      async with create_async_sessionmaker(engine)() as session:
        try:
          totals = await sweep_historical_result_repairs(
            session, commit=commit, company_id=company_id, period_id=period_id, user_id=user_id, checkpoint=session.commit, log=typer.echo, err=_err
          )
        finally:
          await session.rollback()
  finally:
    await engine.dispose()
  print_summary(typer.echo, totals, commit=commit)
  return 1 if totals.failed > 0 else 0


@app.command("validate-ixbrl")
def validate_ixbrl_command(
  file: Annotated[str | None, typer.Argument(help="The generated årsredovisning (.xhtml).")] = None,
  package: Annotated[str | None, typer.Option("--package", help="Taxonomy package (default: the one the document's schemaRef names).")] = None,
  no_calc: Annotated[bool, typer.Option("--no-calc", help="Leave the calculation sums out (an ekonomisk förening's document).")] = False,
) -> None:
  """Validate a generated iXBRL årsredovisning against the official taxonomy package using Arelle."""
  code = validate(file, package, no_calc=no_calc)
  if code:
    raise typer.Exit(code)


@app.command("sim-build")
def sim_build_command(
  until: Annotated[str | None, typer.Option("--until", callback=_value, help="Stop after this date, partway through the company's life.")] = None,
  state: Annotated[str | None, typer.Option("--state", callback=_value, help="Where to write the state (default: .local/sim/state.json).")] = None,
  reset: Annotated[bool, typer.Option("--reset", help="Start from a freshly migrated database.")] = False,
) -> None:
  """Build the simulated company into a throwaway database and write what its tests need to .local/sim/state.json."""
  from api.cli.closing.sim_build import build

  try:
    asyncio.run(build(until=until, state_file=state, reset=reset))
  except Exception as e:
    _err(str(e))
    raise typer.Exit(1) from e
