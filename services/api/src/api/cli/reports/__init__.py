"""reports' scripts (reports.script.01): scripts/reconcile-reports.ts.

  uv run python -m api.cli reports reconcile --out /tmp/reconcile [--env-file <file>] [--concurrency 3] \\
    [--company <uuid>[,<uuid>]] [--limit N] [--force] [--summarize-only]

Read-only reconciliation: every report agrees with every other. For every company and every fiscal year it runs the report
generators the app serves (saldobalans, huvudbok, balansräkning, balansrapport, resultaträkning, resultatrapport, momsrapport,
IB/UB continuity) and checks the identities that must hold between them, to the öre:

  ledger_balance     the saldobalans balances (debet = kredit), so the balansräkning balances (tillgångar = EK + skulder)
  tb_vs_gl           saldobalans = huvudbok, per account: IB, debet, kredit, UB
  bs_vs_tb           balansräkning = saldobalans class 1-2 (+ beräknat resultat from everything else)
  br_vs_bs           balansrapport = balansräkning (totals, beräknat resultat)
  is_vs_ledger       resultaträkning = huvudbok class 3-8, per account
  rr_vs_is           resultatrapport = resultaträkning (net result)
  result_vs_equity   årets resultat (resultaträkning) = change in eget kapital on the balansräkning less owner/capital movements;
                     the residual is decomposed by cause
  continuity         IB of the year = UB of the year before, per account, and result accounts open at zero
  vat_vs_26xx        momsrapport ruta 49 = movement on the moms accounts (26xx) in each redovisningsperiod, outside the
                     momsredovisning verifikat; the residual is decomposed
  entry_outside_year verifikat whose date lies outside the fiscal year they are booked in (saldobalans counts them by year,
                     momsrapport and derived IB by date)

READ-ONLY BY CONSTRUCTION: every transaction is opened READ ONLY, so Postgres refuses any write (Accounted wrapped its Supabase
client instead). `--env-file` names a Fortknox settings file (FORTKNOX_POSTGRES_* of the target; the default is the API's own
settings) and the banner prints the database.

Output (customer data: keep it outside the repo):
  <out>/companies/<company_id>.json   one result per company (resumable)
  <out>/findings.csv                  every disagreement, one per row
  <out>/summary.md                    counts per check and cause
"""

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any
from uuid import UUID

import typer
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
  from api.cli.reports.reconcile_types import CompanyMeta, CompanyResult

app = typer.Typer(no_args_is_help=True, help="Report tools (read-only reconciliation of every report against every other).")

type SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


# A callback keeps the command a named subcommand while it is the group's only one.
@app.callback()
def _reports() -> None:
  pass


@dataclass(frozen=True, slots=True)
class ReconcileOptions:
  out_dir: Path
  companies: list[UUID] | None = None
  limit: int | None = None
  force: bool = False
  concurrency: int = 3


@dataclass(frozen=True, slots=True)
class ReadOnlyDatabase:
  session: SessionFactory
  requests: Callable[[], int]


@app.command("reconcile")
def reconcile_command(
  out: Annotated[Path, typer.Option("--out", help="Directory for the results; customer data, so outside the repo.")],
  env_file: Annotated[Path | None, typer.Option("--env-file", help="Settings file of the target (default: the API's own).")] = None,
  concurrency: Annotated[int, typer.Option("--concurrency", min=1, help="Companies reconciled at a time.")] = 3,
  company: Annotated[str | None, typer.Option("--company", help="Only these companies: <uuid>[,<uuid>].")] = None,
  limit: Annotated[int | None, typer.Option("--limit", help="Only the first N companies.")] = None,
  force: Annotated[bool, typer.Option("--force", help="Also redo companies that already have a result in --out.")] = False,
  summarize_only: Annotated[bool, typer.Option("--summarize-only", help="Rewrite findings.csv and summary.md from the results in --out.")] = False,
) -> None:
  """Check that every report agrees with every other, per company and fiscal year. Never writes to the database."""
  from api.cli.reports.reconcile_output import summarize

  (out / "companies").mkdir(parents=True, exist_ok=True)
  if summarize_only:
    typer.echo(summarize(out))
    return
  try:
    only = [UUID(value) for value in company.split(",") if value] if company is not None else None
  except ValueError:
    typer.echo("--company must be a uuid, or several separated by commas", err=True)
    raise typer.Exit(1) from None
  if env_file is not None and not env_file.is_file():
    typer.echo(f"Cannot read settings file: {env_file}", err=True)
    raise typer.Exit(1)
  options = ReconcileOptions(out_dir=out, companies=only, limit=limit, force=force, concurrency=concurrency)
  try:
    asyncio.run(_reconcile(_target_settings(env_file), options))
  except Exception as e:
    typer.echo(str(e), err=True)
    raise typer.Exit(1) from e


def _target_settings(env_file: Path | None) -> Any:
  from api.settings import Settings, settings

  return settings if env_file is None else Settings(_env_file=env_file)  # type: ignore[call-arg]


async def _reconcile(target_settings: Any, options: ReconcileOptions) -> None:
  from api.bookkeeping.year_end_undo import target_label

  target = target_label(
    user=target_settings.POSTGRES_USER, host=target_settings.POSTGRES_HOST, port=target_settings.POSTGRES_PORT, database=target_settings.POSTGRES_DB
  )
  typer.echo(f"Target: {target} (read-only)", err=True)
  async with read_only_database(target_settings, options.concurrency) as database:
    typer.echo(await run_reconcile(database, options))


@asynccontextmanager
async def read_only_database(target_settings: Any, pool_size: int) -> AsyncIterator[ReadOnlyDatabase]:
  """Sessions whose every transaction is READ ONLY, and the count of the statements they sent."""
  from api.common.db import DBContext, db_context
  from api.common.db.postgres import create_async_engine, create_async_sessionmaker

  engine = create_async_engine(
    dsn=str(target_settings.get_postgres_dsn("asyncpg")),
    application_name=f"{target_settings.ENV.value}.reconcile-reports",
    pool_size=pool_size,
    pool_recycle=target_settings.DATABASE_POOL_RECYCLE_SECONDS,
    command_timeout=target_settings.DATABASE_COMMAND_TIMEOUT_SECONDS,
  )
  requests = 0

  def count(*_: Any) -> None:
    nonlocal requests
    requests += 1

  event.listen(engine.sync_engine, "before_cursor_execute", count)
  sessions = create_async_sessionmaker(engine.execution_options(postgresql_readonly=True))

  @asynccontextmanager
  async def session() -> AsyncIterator[AsyncSession]:
    async with sessions() as opened:
      try:
        yield opened
      finally:
        await opened.rollback()

  try:
    # The service role's context: a system actor, no user, so every company is read.
    with db_context(DBContext(actor_type="system", actor_label="cli:reconcile-reports")):
      yield ReadOnlyDatabase(session, lambda: requests)
  finally:
    await engine.dispose()


async def run_reconcile(database: ReadOnlyDatabase, options: ReconcileOptions) -> str:
  """main() of the script: every company without a result in --out yet (all of them with --force), `concurrency` at a time, then the
  summary, which it returns."""
  from api.cli.reports.reconcile_output import summarize, write_result
  from api.cli.reports.reconcile_repository import ReconcileRepository

  companies_dir = options.out_dir / "companies"
  companies_dir.mkdir(parents=True, exist_ok=True)
  async with database.session() as session:
    companies = await ReconcileRepository(session).companies(options.companies)
  if options.limit:
    companies = companies[: options.limit]
  todo = [c for c in companies if options.force or not (companies_dir / f"{c['id']}.json").exists()]
  typer.echo(f"{len(companies)} companies, {len(todo)} to run, concurrency {options.concurrency}", err=True)

  done, started = 0, time.monotonic()
  queue = iter(todo)

  async def worker() -> None:
    nonlocal done
    for company in queue:
      entries, result = await _company_result(database, company)
      write_result(companies_dir, result)
      done += 1
      if result["findings"] or done % 50 == 0:
        rate = done / max(time.monotonic() - started, 0.001)
        typer.echo(
          f"[{done}/{len(todo)}] {company['id']} entries={entries} findings={len(result['findings'])} {result['ms']}ms "
          + f"req={database.requests()} {rate:.2f}/s",
          err=True,
        )

  await asyncio.gather(*(worker() for _ in range(options.concurrency)))
  return summarize(options.out_dir)


async def _company_result(database: ReadOnlyDatabase, company: "CompanyMeta") -> tuple[int, "CompanyResult"]:
  """The company's verifikat count and its result; a company that cannot be reconciled is a finding of its own."""
  from api.cli.reports.reconcile_company import error_message, reconcile_company
  from api.cli.reports.reconcile_repository import ReconcileRepository
  from api.cli.reports.reconcile_types import ZERO, CompanyBooks

  nothing: CompanyResult = {"company": company, "periods": [], "findings": [], "ms": 0, "requests": 0}
  async with database.session() as session:
    entries = await ReconcileRepository(session).entry_count(company["id"])
    if entries == 0:
      return entries, nothing
    try:
      async with session.begin_nested():
        return entries, await reconcile_company(session, company, database.requests)
    except Exception as error:
      books = CompanyBooks(company, [], [])
      books.find(None, "report_error", "company_threw", ZERO, {"message": error_message(error)})
      return entries, {**nothing, "findings": books.findings}
