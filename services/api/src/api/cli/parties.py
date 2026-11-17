"""parties' scripts (parties.script.01): scripts/parties/* and scripts/repair-customer-personal-number-in-org-number.ts.

  uv run python -m api.cli parties draw-golden-set [--out dev_docs/parties/golden/golden-<date>.jsonl]
  uv run python -m api.cli parties draw-selection-gold [--out dev_docs/parties/golden/selection-<date>.jsonl]
  uv run python -m api.cli parties eval-preclassifier --golden <labelled.jsonl> [--out <report.json>] [--no-llm] [--batch 25]
  uv run python -m api.cli parties eval-selection --gold <selection.jsonl> [--out <report.json>] [--llm] [--limit 300]
  uv run python -m api.cli parties repair-customer-personal-number-in-org-number [--confirm] [--company <uuid>]

The draws read the database the API's settings point at (FORTKNOX_POSTGRES_*), in a transaction that is rolled back.
The evaluations read the AI configuration from the same settings (Accounted's --env file flag is not carried: set the
FORTKNOX_AI_* variables for the run instead). The logic lives in api.parties.golden_draws, eval_preclassifier,
eval_selection and api.customers.personal_number_repair; these commands parse the flags, print and pick the exit code
as the TS scripts did.
"""

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

import typer
from sqlalchemy.ext.asyncio import AsyncSession

app = typer.Typer(no_args_is_help=True, help="Parties tools (resolver shadow evaluations and their draws, the customer personnummer repair).")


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


def _write_jsonl(out: Path | None, rows: list[dict]) -> None:  # type: ignore[type-arg]
  from api.common.js_json import js_stringify

  body = "".join(js_stringify(row) + "\n" for row in rows)
  if out is None:
    sys.stdout.write(body)
    return
  out.parent.mkdir(parents=True, exist_ok=True)
  out.write_text(body, encoding="utf-8")
  _err(f"wrote {len(rows)} rows to {out}")


async def _draw(kind: str, out: Path | None) -> None:
  from api.common.js_json import js_stringify
  from api.parties.golden_draws import draw_golden_set, draw_selection_gold

  async with _session("parties-draw") as session:
    try:
      if kind == "golden":
        keys, base_rate = await draw_golden_set(session)
        _write_jsonl(out, keys)
        _err(f"bankgiro base rate: {js_stringify(base_rate)}")
      else:
        _write_jsonl(out, await draw_selection_gold(session))
    finally:
      await session.rollback()


@app.command("draw-golden-set")
def draw_golden_set_command(
  out: Annotated[Path | None, typer.Option("--out", help="JSONL to write the keys to (default: stdout). Keep it under dev_docs/.")] = None,
) -> None:
  """Read-only: the stratified draw of counterparty keys for labelling, and the payee bankgiro-change base rate."""
  asyncio.run(_draw("golden", out))


@app.command("draw-selection-gold")
def draw_selection_gold_command(
  out: Annotated[Path | None, typer.Option("--out", help="JSONL to write the anchors to (default: stdout). Keep it under dev_docs/.")] = None,
) -> None:
  """Read-only: the document-anchored ground truth for the selection step (keys sharing an OCR-read org number)."""
  asyncio.run(_draw("selection", out))


@app.command("eval-preclassifier")
def eval_preclassifier_command(
  golden: Annotated[str | None, typer.Option("--golden", help="The labelled golden JSONL.")] = None,
  out: Annotated[str | None, typer.Option("--out", help="Report path (default: next to the input, .eval.json).")] = None,
  no_llm: Annotated[bool, typer.Option("--no-llm", help="Score the rules only; no AI call.")] = False,
  batch: Annotated[int, typer.Option("--batch", help="Keys per model call.")] = 25,
) -> None:
  """Shadow evaluation of the key pre-classifier (rules, and the model zero-shot and few-shot) against the golden set."""
  from api.parties.eval_preclassifier import run

  try:
    asyncio.run(run(golden=golden, out=out, batch_size=batch, run_llm=not no_llm, log=typer.echo))
  except Exception as e:
    _err(repr(e))
    raise typer.Exit(1) from e


@app.command("eval-selection")
def eval_selection_command(
  gold: Annotated[str | None, typer.Option("--gold", help="The selection gold JSONL.")] = None,
  out: Annotated[str | None, typer.Option("--out", help="Report path (default: next to the input, .eval.json).")] = None,
  llm: Annotated[bool, typer.Option("--llm", help="Also score the model selector (sends voucher text to the AI provider).")] = False,
  limit: Annotated[int, typer.Option("--limit", help="Anchors to score.")] = 300,
) -> None:
  """Shadow evaluation of the selection step (rules, and with --llm the model) against document-anchored truth."""
  from api.parties.eval_selection import run

  try:
    asyncio.run(run(gold=gold, out=out, limit=limit, run_llm=llm, log=typer.echo))
  except Exception as e:
    _err(repr(e))
    raise typer.Exit(1) from e


@app.command("repair-customer-personal-number-in-org-number")
def repair_customer_personal_number_command(
  confirm: Annotated[bool, typer.Option("--confirm", help="Perform the writes. Without it the run is read-only.")] = False,
  company: Annotated[str | None, typer.Option("--company", help="Limit either mode to one company.")] = None,
) -> None:
  """One-off repair: move an individual customer's personnummer out of org_number into the encrypted personal_number.
  Dry run unless --confirm. Never prints a personnummer."""
  from api.customers.personal_number_repair import MISSING_KEY_MESSAGE, encryption_key_configured

  # Refuse to WRITE without the real key: encrypting with the dev fallback key would make the values unreadable in
  # production. The dry run encrypts nothing, so it runs without it.
  if confirm and not encryption_key_configured():
    _err(MISSING_KEY_MESSAGE)
    raise typer.Exit(1)
  try:
    asyncio.run(_repair(confirm=confirm, company=company))
  except Exception as e:
    _err(str(e))
    raise typer.Exit(1) from e


async def _repair(*, confirm: bool, company: str | None) -> None:
  from api.common.db import DBContext, db_context
  from api.customers.personal_number_repair import ACTOR_LABEL, repair_customer_personal_numbers

  with db_context(DBContext(actor_type="system", actor_label=ACTOR_LABEL)):
    async with _session("repair-customer-personal-number") as session:
      try:
        await repair_customer_personal_numbers(
          session, confirm=confirm, only_company=company, target=_target(), log=typer.echo, warn=_err, checkpoint=session.commit
        )
      finally:
        await session.rollback()
