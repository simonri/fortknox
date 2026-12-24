"""banking's scripts (banking.script.01): scripts/heal-twin-cash-accounts.ts and
scripts/repair-stranded-categorized-transactions.ts.

  uv run python -m api.cli banking heal-twin-cash-accounts --env <file> [--company <uuid>]
  uv run python -m api.cli banking heal-twin-cash-accounts --env <file> --company <uuid> --actor-user-id <uuid> \\
    --operation-id <uuid> --execute
  uv run python -m api.cli banking heal-twin-cash-accounts --env <file> --company <uuid> --verify-operation <uuid>
  uv run python -m api.cli banking heal-twin-cash-accounts --env <file> --inspect-history [--company <uuid> [--started-event <uuid>]]
  uv run python -m api.cli banking repair-stranded-categorized-transactions [--env <file>] [--company <uuid>] [--verbose]
  uv run python -m api.cli banking repair-stranded-categorized-transactions --company <uuid> --actor-user-id <uuid> \\
    --execute [--include-locked] [--include-sandbox]

Both are dry runs by default and write one company at a time after a typed confirmation; never run by a loop (an
operator decides per company). `--env` names a Fortknox settings file (FORTKNOX_POSTGRES_* of the target); the banner
prints the database it points at. The twin merge lives in api.cash_accounts.heal_twins, the stranded-row repair in
api.transactions.stranded_repair; these commands list, confirm and drive them as the TS scripts did.
"""

import asyncio
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

import typer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

app = typer.Typer(no_args_is_help=True, help="Banking repair tools (twin cash accounts, stranded categorized bank rows).")

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
# Accounted refused its developer file .env.local as a repair target; Fortknox's developer files are .env and
# .env.testing (api.settings), refused the same way.
_NOT_REPAIR_TARGETS = frozenset({".env.local", ".env", ".env.testing"})

HEAL_ACTOR_LABEL = "heal-twin-cash-accounts script"
STRANDED_ACTOR_LABEL = "api.cli banking repair-stranded-categorized-transactions (#2057)"

type Ask = Callable[[str], str]
type Step = Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class Out:
  log: Callable[[str], None]
  err: Callable[[str], None]


def _uuid(value: str | None) -> bool:
  return value is not None and UUID_RE.fullmatch(value) is not None


def _target_settings(env_file: Path | None, *, file_overrides_env: bool = False) -> Any:
  """The settings of the run's target. With `file_overrides_env` the file's values win over the process environment
  (heal-twin's dotenv `override: true`: the file named on the command line is the target, whatever the shell holds);
  otherwise the environment wins, as dotenv without override (repair-stranded)."""
  from api.settings import Settings, settings

  if env_file is None:
    return settings
  if not file_overrides_env:
    return Settings(_env_file=env_file)  # type: ignore[call-arg]

  class FileFirstSettings(Settings):
    @classmethod
    def settings_customise_sources(cls, settings_cls: Any, init_settings: Any, env_settings: Any, dotenv_settings: Any, file_secret_settings: Any) -> Any:
      return init_settings, dotenv_settings, env_settings, file_secret_settings

  return FileFirstSettings(_env_file=env_file)  # type: ignore[call-arg]


def _target_label(target_settings: Any) -> str:
  from api.bookkeeping.year_end_undo import target_label

  return target_label(
    user=target_settings.POSTGRES_USER, host=target_settings.POSTGRES_HOST, port=target_settings.POSTGRES_PORT, database=target_settings.POSTGRES_DB
  )


@asynccontextmanager
async def _session(target_settings: Any, application: str, actor_label: str) -> AsyncIterator[AsyncSession]:
  from api.common.db import DBContext, db_context
  from api.common.db.postgres import create_async_engine, create_async_sessionmaker

  engine = create_async_engine(
    dsn=str(target_settings.get_postgres_dsn("asyncpg")),
    application_name=f"{target_settings.ENV.value}.{application}",
    pool_size=1,
    pool_recycle=target_settings.DATABASE_POOL_RECYCLE_SECONDS,
    command_timeout=target_settings.DATABASE_COMMAND_TIMEOUT_SECONDS,
  )
  try:
    # The service role's context: a system actor, no user (the attribution is the explicit actor of each write).
    with db_context(DBContext(actor_type="system", actor_label=actor_label)):
      async with create_async_sessionmaker(engine)() as session:
        try:
          yield session
        finally:
          await session.rollback()
  finally:
    await engine.dispose()


def _ask(prompt: str) -> str:
  try:
    return input(prompt)
  except EOFError:
    return ""


def _err(message: str) -> None:
  typer.echo(message, err=True)


# ── heal-twin-cash-accounts ───────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class HealOptions:
  env_file: str
  company_id: str | None = None
  actor_user_id: str | None = None
  execute: bool = False
  operation_id: str | None = None
  verify_operation: str | None = None
  inspect_history: bool = False
  started_event: str | None = None


def heal_options_error(o: HealOptions) -> str | None:
  """The TS script's flag checks after the env file, in its order: the first message that refuses the run."""
  if o.company_id and not _uuid(o.company_id):
    return "--company must be a uuid"
  if o.execute and not o.company_id:
    return "--execute needs --company <uuid>: the merge is decided one company at a time"
  if o.execute and not _uuid(o.actor_user_id):
    return "--execute needs --actor-user-id <uuid> (recorded in behandlingshistorik)"
  if o.execute and not _uuid(o.operation_id):
    return "--execute needs --operation-id <uuid>; retain this ID for retries and receipt recovery"
  if o.verify_operation and (o.execute or not o.company_id or not _uuid(o.verify_operation)):
    return "--verify-operation needs --company and a valid operation UUID; it is read-only"
  if (o.inspect_history and (o.execute or o.verify_operation)) or (
    o.started_event is not None and (not o.inspect_history or not o.company_id or not _uuid(o.started_event))
  ):
    return "--inspect-history is read-only; --started-event requires --inspect-history, --company and a valid UUID"
  return None


def _tpl(value: Any) -> str:
  """A JS template-literal interpolation of a JSON value (null prints as null)."""
  if value is None:
    return "null"
  if isinstance(value, bool):
    return "true" if value else "false"
  if isinstance(value, int | float):
    from api.common.js_json import js_number

    return js_number(value)
  return str(value)


def _keeper_ledger(group: Mapping[str, Any]) -> str:
  """`${group.keeper?.ledger_account}`: undefined without a keeper."""
  keeper = group.get("keeper")
  return _tpl(keeper.get("ledger_account")) if isinstance(keeper, Mapping) else "undefined"


def _keeper_id(group: Mapping[str, Any]) -> str:
  keeper = group.get("keeper")
  return _tpl(keeper.get("id")) if isinstance(keeper, Mapping) else "undefined"


def _join(values: Any, sep: str) -> str:
  """Array.prototype.join: null and undefined elements print as ''."""
  return sep.join("" if v is None else _tpl(v) for v in values or [])


def print_heal_result(result: Mapping[str, Any], log: Callable[[str], None]) -> None:
  log(f"\nCompany {result['companyId']}: {len(result['groups'])} twin group(s), plan {result['fingerprint']}")
  for group in result["groups"]:
    # The IBAN is not printed: the report is pasted into tickets.
    head = f"  ledgers {_join(group.get('ledgers'), ' + ')} (posted lines on: {_join(group.get('postedLedgers'), ', ') or 'none'})"
    skipped = group.get("skipped")
    if skipped == "already-merged":
      log(f"{head}\n    already merged, nothing to do (keeps {_keeper_ledger(group)})")
      continue
    if skipped:
      routed = f" (sync routes to {_tpl(group.get('accountsDataLedgerFrom'))})" if skipped == "routing-outside-group" else ""
      log(f"{head}\n    SKIPPED: {skipped}{routed}")
      continue
    log(f"{head}\n    keep {_keeper_ledger(group)} ({_keeper_id(group)})")
    if group.get("accountsDataLedgerFrom") is not None:
      log(f"    sync routing {_tpl(group['accountsDataLedgerFrom'])} -> {_keeper_ledger(group)}")
    for row in group.get("retired") or []:
      log(
        f"    {_tpl(row.get('ledger_account'))} ({_tpl(row.get('id'))}): {_tpl(row.get('outcome'))}, "
        + f"{_tpl(row.get('movable'))} transaction(s) move, {_tpl(row.get('staying'))} stay"
      )


def print_verification(result: Mapping[str, Any], log: Callable[[str], None]) -> int:
  """printVerification; answers the exit code it sets (3 unless consistent), which the run keeps going with."""
  log(f"Current verification: {result['status']} ({result['verifiedAt']})")
  checked = (_tpl(result.get(k) if result.get(k) is not None else 0) for k in ("cashAccountsChecked", "transactionsChecked", "journalsChecked"))
  accounts, transactions, journals = checked
  log(f"Checked {accounts} cash accounts, {transactions} transactions and {journals} journals.")
  for issue in result["issues"]:
    log(f"  {_tpl(issue.get('kind'))}: {_tpl(issue.get('id'))}")
  for issue in result["routingIssues"]:
    cash = issue.get("cashAccountId")
    log(f"  routing {_tpl(issue.get('kind'))}: connection {_tpl(issue.get('connectionId'))}, cash account {_tpl(cash) if cash is not None else 'missing'}")
  if result["status"] == "insufficient-evidence":
    log("This historical event lacks the state evidence required for complete verification. It needs a separate recovery review.")
  return 0 if result["status"] == "consistent" else 3


async def companies_with_twins(session: AsyncSession) -> list[str]:
  """Companies holding at least one twin group (two cash_accounts rows with one physical key), sorted."""
  from api.cash_accounts.service import physical_account_key

  rows = (
    await session.execute(text("SELECT id::text AS id, company_id::text AS company_id, iban, currency FROM cash_accounts WHERE iban IS NOT NULL ORDER BY id"))
  ).mappings()
  seen: set[str] = set()
  twins: set[str] = set()
  for row in rows:
    key = physical_account_key(row)
    if not key:
      continue
    scoped = f"{row['company_id']}|{key}"
    if scoped in seen:
      twins.add(row["company_id"])
    seen.add(scoped)
  return sorted(twins)


async def run_heal_twins(session: AsyncSession, o: HealOptions, *, target: str, out: Out, ask: Ask, checkpoint: Step, release: Step) -> int:
  """The script's main(): inspect, verify, recover a committed receipt, or plan (every company with twins, or one)
  and, with --execute, merge after the typed `MERGE <fingerprint>` confirmation. `release` ends a read transaction
  before the prompt; `checkpoint` commits the heal. Answers the exit code."""
  from api.cash_accounts.heal_twins import get_twin_repair_receipt, heal_twin_cash_accounts, report_historical_twin_repairs, verify_twin_repair

  log = out.log
  log(f"Target: {target} ({o.env_file})")
  log("Mode: EXECUTE" if o.execute else "Mode: dry run, nothing is written")

  if o.inspect_history:
    reports = await report_historical_twin_repairs(session, o.company_id, o.started_event)
    log(json.dumps(reports, indent=2, ensure_ascii=False))
    log(f"{len(reports)} historical event(s) inspected. This reports current consistency, not proof of an original commit.")
    log("No history was appended. Review any recovery outcome before recording it; partial states need a specific recovery plan.")
    return 3 if any(r["classification"] != "consistent-with-completion" for r in reports) else 0

  if o.verify_operation and o.company_id:
    return print_verification(await verify_twin_repair(session, o.company_id, o.verify_operation), log)

  recovery_id = o.operation_id if o.execute else None
  if recovery_id and o.company_id:
    receipt = await get_twin_repair_receipt(session, o.company_id, recovery_id)
    if receipt:
      log(f"Committed receipt for operation {recovery_id}:")
      print_heal_result(receipt, log)
      return print_verification(await verify_twin_repair(session, o.company_id, recovery_id), log)

  company_ids = [o.company_id] if o.company_id else await companies_with_twins(session)
  healable = 0
  fingerprint = ""
  for company_id in company_ids:
    result = await heal_twin_cash_accounts(session, company_id, {"dryRun": True})
    print_heal_result(result, log)
    fingerprint = result["fingerprint"]
    healable += sum(1 for g in result["groups"] if not g.get("skipped"))
  await release()
  log(f"\n{len(company_ids)} company(ies), {healable} group(s) would be merged.")
  if not o.execute or not o.company_id or not o.actor_user_id or not o.operation_id:
    return 0
  if healable == 0:
    log("Nothing to merge.")
    return 0

  log(f"Operation: {o.operation_id}. Retain this ID if the response is lost.")
  answer = ask(f'\nType "MERGE {fingerprint}" to merge these {healable} group(s): ')
  if answer.strip() != f"MERGE {fingerprint}":
    log("Aborted, nothing written.")
    return 2

  written = await heal_twin_cash_accounts(
    session,
    o.company_id,
    {
      "dryRun": False,
      "expectedFingerprint": fingerprint,
      "operationId": o.operation_id,
      "actor": {"type": "user", "id": o.actor_user_id, "label": HEAL_ACTOR_LABEL},
    },
  )
  await checkpoint()
  print_heal_result(written, log)
  log("\nDone. After-state (dry run):")
  print_heal_result(await heal_twin_cash_accounts(session, o.company_id, {"dryRun": True}), log)
  return print_verification(await verify_twin_repair(session, o.company_id, o.operation_id), log)


@app.command("heal-twin-cash-accounts")
def heal_twin_cash_accounts_command(
  env: Annotated[str | None, typer.Option("--env", help="Explicit settings file of the repair target; the banner identifies it.")] = None,
  company: Annotated[str | None, typer.Option("--company", help="Restrict to one company (required with --execute).")] = None,
  actor_user_id: Annotated[str | None, typer.Option("--actor-user-id", help="The person running the merge, recorded as the actor.")] = None,
  execute: Annotated[bool, typer.Option("--execute", help="Write; without it nothing is changed.")] = False,
  operation_id: Annotated[str | None, typer.Option("--operation-id", help="Stable ID required for execution; reuse on a retry.")] = None,
  verify_operation: Annotated[str | None, typer.Option("--verify-operation", help="Read the committed receipt and current plan.")] = None,
  inspect_history: Annotated[bool, typer.Option("--inspect-history", help="Read-only reports for historical started-only events.")] = False,
  started_event: Annotated[str | None, typer.Option("--started-event", help="Inspect one historical event, with --company.")] = None,
) -> None:
  """Merge twin cash_accounts rows (one physical bank account, same IBAN and currency). Posted journal entries are
  never touched; a group whose posted lines already sit on two ledgers is reported and left alone. Dry run unless
  --execute."""
  if not env or re.split(r"[\\/]", env)[-1] in _NOT_REPAIR_TARGETS:
    _err("--env must name an explicit repair environment file; .env, .env.testing and .env.local are not repair targets")
    raise typer.Exit(1)
  env_path = Path(env)
  if not env_path.is_file():
    _err(f"Cannot read repair environment file: {env}")
    raise typer.Exit(1)
  options = HealOptions(
    env_file=env,
    company_id=company,
    actor_user_id=actor_user_id,
    execute=execute,
    operation_id=operation_id,
    verify_operation=verify_operation,
    inspect_history=inspect_history,
    started_event=started_event,
  )
  if (message := heal_options_error(options)) is not None:
    _err(message)
    raise typer.Exit(1)
  target_settings = _target_settings(env_path, file_overrides_env=True)
  code = asyncio.run(_heal(target_settings, options))
  if code:
    raise typer.Exit(code)


async def _heal(target_settings: Any, options: HealOptions) -> int:
  try:
    async with _session(target_settings, "heal-twin-cash-accounts", "cli:heal-twin-cash-accounts") as session:
      return await run_heal_twins(
        session,
        options,
        target=_target_label(target_settings),
        out=Out(log=typer.echo, err=_err),
        ask=_ask,
        checkpoint=session.commit,
        release=session.rollback,
      )
  except Exception as e:
    _err(str(e))
    return 1


# ── repair-stranded-categorized-transactions ──────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class StrandedOptions:
  env_file: str = "(API settings)"
  company_id: str | None = None
  actor_user_id: str | None = None
  execute: bool = False
  include_locked: bool = False
  include_sandbox: bool = False
  verbose: bool = False


def stranded_options_error(o: StrandedOptions) -> str | None:
  if o.company_id and not _uuid(o.company_id):
    return "--company must be a uuid"
  if o.execute and not o.company_id:
    return "--execute needs --company <uuid>: the repair is decided one company at a time"
  if o.execute and not _uuid(o.actor_user_id):
    return "--execute needs --actor-user-id <uuid> (recorded in behandlingshistorik)"
  return None


@dataclass(slots=True)
class CompanySummary:
  company_id: str
  is_sandbox: bool
  rows: int
  first_date: str
  last_date: str
  by_lock: dict[str, int]


def summarize(rows: list[Mapping[str, Any]]) -> list[CompanySummary]:
  """Per company: row count, first and last date and the count per lock state; most rows first (stable)."""
  by_company: dict[str, CompanySummary] = {}
  for r in rows:
    s = by_company.get(r["company_id"])
    if s is None:
      s = CompanySummary(r["company_id"], r["is_sandbox"], 0, r["transaction_date"], r["transaction_date"], {})
      by_company[r["company_id"]] = s
    s.rows += 1
    s.first_date = min(s.first_date, r["transaction_date"])
    s.last_date = max(s.last_date, r["transaction_date"])
    s.by_lock[r["lock_state"]] = s.by_lock.get(r["lock_state"], 0) + 1
  return sorted(by_company.values(), key=lambda s: -s.rows)


def lock_line(by_lock: Mapping[str, int]) -> str:
  return " ".join(f"{k}={v}" for k, v in sorted(by_lock.items()))


async def company_names(session: AsyncSession, ids: list[str]) -> dict[str, str]:
  names: dict[str, str] = {}
  for i in range(0, len(ids), 100):
    rows = await session.execute(
      text("SELECT id::text AS id, name FROM companies WHERE id = ANY(CAST(:ids AS uuid[]))"),
      {"ids": ids[i : i + 100]},
    )
    for c in rows.mappings():
      names[c["id"]] = c["name"] or ""
  return names


def print_breakdown(title: str, summaries: list[CompanySummary], names: Mapping[str, str], log: Callable[[str], None]) -> None:
  total = sum(s.rows for s in summaries)
  log(f"\n{title}: {total} rows in {len(summaries)} companies")
  for s in summaries:
    log(f"  {s.company_id}  {s.rows:>4} rows  {s.first_date}..{s.last_date}  [{lock_line(s.by_lock)}]  {names.get(s.company_id, '')}")


def _amount(value: Any) -> str:
  """`${r.amount}` of PostgREST's JSON number."""
  from api.common.js_json import js_number

  return js_number(float(value))


async def run_stranded_repair(
  session: AsyncSession, o: StrandedOptions, *, target: str, out: Out, ask: Ask, checkpoint: Step, release: Step, correlation_id: str | None = None
) -> int:
  """The script's main(): the dry-run breakdown (non-sandbox and sandbox companies; locked rows listed and left alone
  unless --include-locked), and with --execute the reset of one company's rows after the typed `REPAIR <n>`
  confirmation, then the remaining count. `release` ends the read transaction before the prompt; `checkpoint` commits
  the write. Answers the exit code."""
  from api.transactions.stranded_repair import repair_stranded_transactions

  log = out.log
  rule = "---------------------------------------------------------"
  log(rule)
  log("Stranded categorized transactions repair (issue #2057)")
  log(rule)
  log(f"Env file    : {o.env_file}")
  log(f"Database    : {target}")
  log(f"Company     : {o.company_id or '(all)'}")
  log(f"Locked rows : {'INCLUDED' if o.include_locked else 'listed, left alone'}")
  log(f"Mode        : {'EXECUTE (writes)' if o.execute else 'DRY RUN (no writes)'}")
  log(rule)

  skip_locked = not o.include_locked
  dry = await repair_stranded_transactions(session, o.company_id, True, skip_locked)
  in_scope = dry if o.include_locked else [r for r in dry if r["lock_state"] == "open"]
  real = summarize([r for r in in_scope if not r["is_sandbox"]])  # type: ignore[misc]
  sandbox = summarize([r for r in in_scope if r["is_sandbox"]])  # type: ignore[misc]
  names = await company_names(session, [s.company_id for s in [*real, *sandbox]])

  print_breakdown("Non-sandbox companies", real, names, log)
  print_breakdown("Sandbox companies (left to cleanup_sandbox_user)", sandbox, names, log)
  if not o.include_locked:
    skipped = len(dry) - len(in_scope)
    if skipped > 0:
      log(f"\n{skipped} rows sit in locked/closed periods or behind the company lock date and are left alone (pass --include-locked to reset them too).")
  if o.verbose:
    log("\nRows:")
    for r in in_scope:
      log(
        f"  {r['company_id']}  {r['transaction_id']}  {r['transaction_date']}  {_amount(r['amount'])} {r['currency']}  "
        + f"{r['previous_category'] or '-'}  {r['lock_state']}"
      )
  await release()

  if not o.execute:
    log("\nDry run only. Re-run with --company <uuid> --actor-user-id <uuid> --execute to write.")
    return 0

  if not in_scope:
    log("\nNothing to repair for this company.")
    return 0
  if any(r["is_sandbox"] for r in in_scope) and not o.include_sandbox:
    out.err("\nThis is a sandbox company. Pass --include-sandbox to repair it anyway.")
    return 1

  answer = ask(f'\nType "REPAIR {len(in_scope)}" to reset these {len(in_scope)} rows to Att bokfora: ')
  if answer.strip() != f"REPAIR {len(in_scope)}":
    log("Aborted, nothing written.")
    return 2

  correlation = correlation_id or str(uuid4())
  written = await repair_stranded_transactions(
    session,
    o.company_id,
    False,
    skip_locked,
    {"type": "user", "id": o.actor_user_id, "label": STRANDED_ACTOR_LABEL},
    correlation,
  )
  await checkpoint()
  repaired = [r for r in written if r["repaired"]]
  skipped_by_race = [r for r in written if not r["repaired"] and (o.include_locked or r["lock_state"] == "open")]
  log(f"\nRepaired {len(repaired)} rows (correlation {correlation}).")
  if skipped_by_race:
    log(f"{len(skipped_by_race)} rows were booked or changed between the dry run and the write and were left alone.")

  after = await repair_stranded_transactions(session, o.company_id, True, skip_locked)
  remaining = after if o.include_locked else [r for r in after if r["lock_state"] == "open"]
  log(f"Remaining stranded rows for this company: {len(remaining)}")
  return 0


@app.command("repair-stranded-categorized-transactions")
def repair_stranded_command(
  env: Annotated[Path | None, typer.Option("--env", help="Settings file of the target (default: the API's own); the banner prints the database.")] = None,
  company: Annotated[str | None, typer.Option("--company", help="Restrict to one company (required with --execute).")] = None,
  actor_user_id: Annotated[str | None, typer.Option("--actor-user-id", help="The person running the repair, recorded as the actor.")] = None,
  execute: Annotated[bool, typer.Option("--execute", help="Write; without it nothing is changed.")] = False,
  include_locked: Annotated[bool, typer.Option("--include-locked", help="Also reset rows in a locked or closed period or behind the lock date.")] = False,
  include_sandbox: Annotated[bool, typer.Option("--include-sandbox", help="Allow a sandbox company (normally left to cleanup_sandbox_user).")] = False,
  verbose: Annotated[bool, typer.Option("--verbose", help="Print every row in the dry run.")] = False,
) -> None:
  """Issue #2057: return bank rows marked as business but never booked (no verifikat anchor) to Att bokfora. Never
  touches a journal entry; one BankTransactionStrandedRepaired event per row. Dry run unless --execute."""
  options = StrandedOptions(
    env_file=str(env) if env is not None else "(API settings)",
    company_id=company,
    actor_user_id=actor_user_id,
    execute=execute,
    include_locked=include_locked,
    include_sandbox=include_sandbox,
    verbose=verbose,
  )
  if (message := stranded_options_error(options)) is not None:
    _err(message)
    raise typer.Exit(1)
  target_settings = _target_settings(env)
  code = asyncio.run(_stranded(target_settings, options))
  if code:
    raise typer.Exit(code)


async def _stranded(target_settings: Any, options: StrandedOptions) -> int:
  try:
    async with _session(target_settings, "repair-stranded-transactions", "cli:repair-stranded-categorized-transactions") as session:
      return await run_stranded_repair(
        session,
        options,
        target=_target_label(target_settings),
        out=Out(log=typer.echo, err=_err),
        ask=_ask,
        checkpoint=session.commit,
        release=session.rollback,
      )
  except Exception as e:
    _err(str(e))
    return 1
