"""documents' scripts (documents.script.02): scripts/backfill-arrivals.ts.

  uv run python -m api.cli documents backfill-arrivals --env <file>
  uv run python -m api.cli documents backfill-arrivals --env <file> --company <uuid> --limit 500
  uv run python -m api.cli documents backfill-arrivals --env <file> --apply

Backfill arrivals for inbox items filed before arrivals existed: reads invoice_inbox_items (and the WhatsApp messages
and documents they point at), plans one arrival per delivery (api.documents.arrivals_backfill) and, with --apply,
records them through api.documents.arrivals. Idempotent: arrivals are keyed on (company, source, source_ref) and their
outputs on (arrival, kind, output). Writes are append-only rows only; no storage object is written and nothing
existing is changed or deleted.

The default is a dry run. --apply writes and asks for the target database unless --yes. `--env` names a Fortknox
settings file (FORTKNOX_POSTGRES_* of the target; the process environment wins over the file, as dotenv without
override did) and is required; .env.local is refused, as Accounted refused its production file.
"""

import asyncio
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

import typer
from sqlalchemy.ext.asyncio import AsyncSession

app = typer.Typer(no_args_is_help=True, help="Documents tools (the arrivals backfill).")


@app.callback()
def _group() -> None:
  """Documents tools (the arrivals backfill)."""


PAGE_SIZE = 500
LOOKUP_CHUNK = 200
ACTOR_LABEL = "api.cli documents backfill-arrivals"

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_RULE = "=" * 78

type Log = Callable[[str], None]


def _err(message: str) -> None:
  typer.echo(message, err=True)


def _ask(prompt: str) -> str:
  try:
    return input(prompt)
  except EOFError:
    return ""


@dataclass
class Totals:
  items: int = 0
  deliveries: set[str] = field(default_factory=set)
  by_source: dict[str, int] = field(default_factory=dict)
  outputs: int = 0
  with_original: int = 0
  skipped: dict[str, int] = field(default_factory=dict)
  created: int = 0
  existing: int = 0
  failed: int = 0


def options_error(*, env: str | None, limit_raw: str | None, company: str | None) -> str | None:
  """The TS script's flag checks, in its order: the first message that refuses the run."""
  from api.documents.js_number import js_parse_int

  if not env:
    return "Refusing to run without an explicit --env <file>. Example: --env .env.staging.local"
  # Normalised before comparing, so './.env.local' is refused too; checked before the file is read.
  if Path(env).resolve().name.lower() == ".env.local":
    return "".join(
      (
        "REFUSING: .env.local points at the production database. Copy the credentials into an ",
        "explicitly named file (e.g. .env.production.backfill) so the intent is on the command line.",
      )
    )
  if limit_raw:
    parsed = js_parse_int(limit_raw)
    if parsed is None or parsed <= 0:
      return "--limit must be a positive integer."
  if company and not _UUID_RE.fullmatch(company):
    return "--company must be a UUID."
  return None


def parse_limit(limit_raw: str | None) -> float:
  from api.documents.js_number import js_parse_int

  parsed = js_parse_int(limit_raw) if limit_raw else None
  return parsed if parsed is not None else math.inf


def print_banner(log: Log, *, env: str, target: str, apply: bool, company: str | None, limit: float) -> None:
  log("")
  log(_RULE)
  log("  arrivals backfill: one arrival per delivery for existing inbox items")
  log(_RULE)
  log(f"  env file        : {env}")
  log(f"  database        : {target}")
  log(f"  mode            : {'APPLY (records arrivals)' if apply else 'DRY RUN (no changes)'}")
  log(f"  company filter  : {company or '(all companies)'}")
  log(f"  limit           : {int(limit) if math.isfinite(limit) else '(none)'}")
  log(_RULE)
  log("")


def _chunks(ids: list[str]) -> list[list[str]]:
  return [ids[i : i + LOOKUP_CHUNK] for i in range(0, len(ids), LOOKUP_CHUNK)]


async def _read_lookup(session: AsyncSession, ids: list[str], table: str) -> list[dict[str, Any]]:
  from api.documents import repository

  read = repository.read_backfill_whatsapp_messages if table == "whatsapp_messages" else repository.read_backfill_documents
  out: list[dict[str, Any]] = []
  for chunk in _chunks(ids):
    found = await read(session, chunk)
    if found.error is not None:
      raise RuntimeError(f"{table} lookup failed: {found.error.get('message')}")
    out.extend(found.rows)
  return out


async def _record(session: AsyncSession, planned: dict[str, Any], totals: Totals, err: Log) -> None:
  from api.documents.arrivals import link_arrival_outputs, record_arrival

  arrival_input: Any = {
    k: planned[k]
    for k in ("company_id", "source", "source_ref", "received_at", "sender", "subject", "message_text", "fetched_by", "source_meta", "original_ref")
    if k in planned
  }
  result = await record_arrival(session, arrival_input)
  if not result:
    totals.failed += 1
    err(f"  failed: {planned['key']}")
    return
  if result["created"]:
    totals.created += 1
  else:
    totals.existing += 1
  if not await link_arrival_outputs(session, result["arrival"], planned["outputs"]):
    err(f"  outputs not linked: {planned['key']}")


async def run_backfill(
  session: AsyncSession,
  *,
  apply: bool,
  company: str | None,
  limit: float,
  log: Log,
  err: Log,
  checkpoint: Callable[[], Awaitable[None]],
  page_size: int = PAGE_SIZE,
) -> int:
  """main() after the confirmation: page the inbox, plan, record with --apply (`checkpoint` commits each arrival, as
  each PostgREST write was its own transaction), print the summary. Answers the exit code."""
  from api.documents import repository
  from api.documents.arrivals_backfill import document_ids_to_read, plan_arrivals, whatsapp_ids_to_read

  totals = Totals()
  offset = 0
  while totals.items < limit:
    size = int(min(page_size, limit - totals.items))
    page = await repository.read_backfill_inbox_page(session, offset=offset, page_size=size, company_id=company)
    if page.error is not None:
      raise RuntimeError(f"invoice_inbox_items page at {offset} failed: {page.error.get('message')}")
    items = page.rows
    if not items:
      break
    totals.items += len(items)

    whatsapp_rows = await _read_lookup(session, whatsapp_ids_to_read(items), "whatsapp_messages")
    document_rows = await _read_lookup(session, document_ids_to_read(items), "document_attachments")
    plan = plan_arrivals(items, whatsapp={r["id"]: r for r in whatsapp_rows}, documents={r["id"]: r for r in document_rows})

    for reason, count in plan["skipped"].items():
      totals.skipped[reason] = totals.skipped.get(reason, 0) + (count or 0)
    for arrival in plan["planned"]:
      # A delivery split across two pages counts once.
      if arrival["key"] not in totals.deliveries:
        totals.deliveries.add(arrival["key"])
        totals.by_source[arrival["source"]] = totals.by_source.get(arrival["source"], 0) + 1
        if arrival.get("original_ref"):
          totals.with_original += 1
      totals.outputs += len(arrival["outputs"])
      if apply:
        await _record(session, dict(arrival), totals, err)
        await checkpoint()
    log(f"  read {totals.items} inbox items, {len(totals.deliveries)} deliveries so far")
    if len(items) < size:
      break
    offset += page_size

  log("")
  log("Summary")
  log(f"  inbox items read      : {totals.items}")
  log(f"  deliveries (arrivals) : {len(totals.deliveries)}")
  for source, count in sorted(totals.by_source.items()):
    log(f"    {source.ljust(20)}: {count}")
  log(f"  with an original      : {totals.with_original}")
  log(f"  outputs to link       : {totals.outputs}")
  log(f"  items skipped         : {sum(totals.skipped.values())}")
  for reason, count in sorted(totals.skipped.items()):
    log(f"    {reason.ljust(28)}: {count}")
  if apply:
    log(f"  arrivals created      : {totals.created}")
    log(f"  already recorded      : {totals.existing}")
    log(f"  failed                : {totals.failed}")
  else:
    log("  DRY RUN: nothing was written. Re-run with --apply to record.")
  return 1 if totals.failed > 0 else 0


async def _main(target_settings: Any, *, apply: bool, company: str | None, limit: float) -> int:
  from api.common.db import DBContext, db_context
  from api.common.db.postgres import create_async_engine, create_async_sessionmaker

  engine = create_async_engine(
    dsn=str(target_settings.get_postgres_dsn("asyncpg")),
    application_name=f"{target_settings.ENV.value}.backfill-arrivals",
    pool_size=1,
    pool_recycle=target_settings.DATABASE_POOL_RECYCLE_SECONDS,
    command_timeout=target_settings.DATABASE_COMMAND_TIMEOUT_SECONDS,
  )
  try:
    with db_context(DBContext(actor_type="system", actor_label=ACTOR_LABEL)):
      async with create_async_sessionmaker(engine)() as session:
        try:
          return await run_backfill(session, apply=apply, company=company, limit=limit, log=typer.echo, err=_err, checkpoint=session.commit)
        finally:
          await session.rollback()
  finally:
    await engine.dispose()


@app.command("backfill-arrivals")
def backfill_arrivals_command(
  env: Annotated[str | None, typer.Option("--env", help="Settings file of the target (FORTKNOX_POSTGRES_*). Required; .env.local is refused.")] = None,
  apply: Annotated[bool, typer.Option("--apply", help="Record the arrivals (default: dry run).")] = False,
  company: Annotated[str | None, typer.Option("--company", help="Only this company's inbox items.")] = None,
  limit: Annotated[str | None, typer.Option("--limit", help="Stop after n inbox items.")] = None,
  yes: Annotated[bool, typer.Option("--yes", help="Skip the confirmation prompt.")] = False,
) -> None:
  """Backfill arrivals for inbox items filed before arrivals existed. Dry run unless --apply."""
  from api.bookkeeping.year_end_undo import target_label
  from api.common.zod import js_trim
  from api.settings import Settings

  if (message := options_error(env=env, limit_raw=limit, company=company)) is not None:
    _err(message)
    raise typer.Exit(1)
  assert env is not None
  env_path = Path(env)
  if not env_path.is_file():
    _err(f"Cannot read settings file: {env}")
    raise typer.Exit(1)
  target_settings = Settings(_env_file=env_path)  # type: ignore[call-arg]
  target = target_label(
    user=target_settings.POSTGRES_USER, host=target_settings.POSTGRES_HOST, port=target_settings.POSTGRES_PORT, database=target_settings.POSTGRES_DB
  )
  item_limit = parse_limit(limit)

  print_banner(typer.echo, env=env, target=target, apply=apply, company=company, limit=item_limit)
  if apply and not yes:
    answer = _ask(f"Type the database ({target}) to proceed, anything else to abort: ")
    if js_trim(answer) != target:
      _err("Aborted.")
      raise typer.Exit(1)

  try:
    code = asyncio.run(_main(target_settings, apply=apply, company=company, limit=item_limit))
  except Exception as e:
    _err(repr(e))
    raise typer.Exit(1) from e
  if code:
    raise typer.Exit(code)
