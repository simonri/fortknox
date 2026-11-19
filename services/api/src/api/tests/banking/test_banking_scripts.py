"""banking.script.01: `api.cli banking heal-twin-cash-accounts` and `repair-stranded-categorized-transactions`
(scripts/heal-twin-cash-accounts.ts, scripts/repair-stranded-categorized-transactions.ts). Accounted had no tests of
the scripts themselves; these pin their flag checks and drive the flows against the migrated database (the RPCs they
call have their own pg tests: test_pg_cash_account_twin_heal.py, test_pg_repair_stranded_transactions.py)."""

from datetime import date
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from api.cli.banking import (
  HealOptions,
  Out,
  StrandedOptions,
  _target_settings,
  app,
  companies_with_twins,
  heal_options_error,
  lock_line,
  run_heal_twins,
  run_stranded_repair,
  stranded_options_error,
  summarize,
)
from api.tests.banking.test_pg_cash_account_twin_heal import set_up
from api.tests.banking.test_pg_repair_stranded_transactions import insert_stranded, tx_state
from api.tests.fixtures.pg import commit_checks, insert_fiscal_period, insert_user, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from typer.testing import CliRunner

U1 = "11111111-1111-4111-8111-111111111111"
U2 = "22222222-2222-4222-8222-222222222222"


class Capture:
  def __init__(self, answer: str = "") -> None:
    self.lines: list[str] = []
    self.errors: list[str] = []
    self.prompts: list[str] = []
    self.answer = answer
    self.commits = 0
    self.releases = 0

  @property
  def out(self) -> Out:
    return Out(log=self.lines.append, err=self.errors.append)

  def ask(self, prompt: str) -> str:
    self.prompts.append(prompt)
    return self.answer

  @property
  def text(self) -> str:
    return "\n".join(self.lines)


def flows(session: AsyncSession, cap: Capture) -> dict[str, Any]:
  async def checkpoint() -> None:
    cap.commits += 1
    await commit_checks(session)

  async def release() -> None:
    cap.releases += 1

  return {"out": cap.out, "ask": cap.ask, "checkpoint": checkpoint, "release": release}


# ── flag checks ──────────────────────────────────────────────────────────────────────────────────────────────────


class TestHealFlags:
  @pytest.mark.parametrize("env", [None, ".env", "config/.env.local", "a\\.env.testing"])
  def test_refuses_a_missing_or_developer_env_file(self, env: str | None) -> None:
    args = ["heal-twin-cash-accounts"] + ([] if env is None else ["--env", env])
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1
    assert "--env must name an explicit repair environment file" in result.output

  def test_refuses_an_unreadable_env_file(self, tmp_path: Path) -> None:
    missing = str(tmp_path / "prod.env")
    result = CliRunner().invoke(app, ["heal-twin-cash-accounts", "--env", missing])
    assert result.exit_code == 1
    assert f"Cannot read repair environment file: {missing}" in result.output

  def test_checks_flags_in_the_script_order(self, tmp_path: Path) -> None:
    env = tmp_path / "prod.env"
    env.write_text("", encoding="utf-8")
    result = CliRunner().invoke(app, ["heal-twin-cash-accounts", "--env", str(env), "--company", "nope"])
    assert result.exit_code == 1
    assert "--company must be a uuid" in result.output

  @pytest.mark.parametrize(
    ("options", "message"),
    [
      (HealOptions(env_file="e", company_id="x"), "--company must be a uuid"),
      (HealOptions(env_file="e", execute=True), "--execute needs --company <uuid>: the merge is decided one company at a time"),
      (HealOptions(env_file="e", execute=True, company_id=U1), "--execute needs --actor-user-id <uuid> (recorded in behandlingshistorik)"),
      (
        HealOptions(env_file="e", execute=True, company_id=U1, actor_user_id=U2),
        "--execute needs --operation-id <uuid>; retain this ID for retries and receipt recovery",
      ),
      (HealOptions(env_file="e", verify_operation=U1), "--verify-operation needs --company and a valid operation UUID; it is read-only"),
      (
        HealOptions(env_file="e", execute=True, company_id=U1, actor_user_id=U2, operation_id=U1, verify_operation=U1),
        "--verify-operation needs --company and a valid operation UUID; it is read-only",
      ),
      (
        HealOptions(env_file="e", inspect_history=True, company_id=U1, verify_operation=U2),
        "--inspect-history is read-only; --started-event requires --inspect-history, --company and a valid UUID",
      ),
      (
        HealOptions(env_file="e", started_event=U1, company_id=U1),
        "--inspect-history is read-only; --started-event requires --inspect-history, --company and a valid UUID",
      ),
      (
        HealOptions(env_file="e", inspect_history=True, started_event=U1),
        "--inspect-history is read-only; --started-event requires --inspect-history, --company and a valid UUID",
      ),
      (HealOptions(env_file="e", execute=True, company_id=U1.upper(), actor_user_id=U2, operation_id=U1), None),
      (HealOptions(env_file="e", inspect_history=True, company_id=U1, started_event=U2), None),
    ],
  )
  def test_heal_options_error(self, options: HealOptions, message: str | None) -> None:
    assert heal_options_error(options) == message


class TestEnvFilePrecedence:
  def test_heal_targets_the_file_over_the_shell(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # heal-twin's dotenv config({ override: true }): the named file wins over the process environment.
    env = tmp_path / "prod.env"
    env.write_text("FORTKNOX_POSTGRES_HOST=filehost\n", encoding="utf-8")
    monkeypatch.setenv("FORTKNOX_POSTGRES_HOST", "shellhost")
    assert _target_settings(env, file_overrides_env=True).POSTGRES_HOST == "filehost"

  def test_stranded_lets_the_shell_win_over_the_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # repair-stranded's dotenv config({ path }) without override: the environment wins.
    env = tmp_path / "prod.env"
    env.write_text("FORTKNOX_POSTGRES_HOST=filehost\n", encoding="utf-8")
    monkeypatch.setenv("FORTKNOX_POSTGRES_HOST", "shellhost")
    assert _target_settings(env).POSTGRES_HOST == "shellhost"


class TestStrandedFlags:
  @pytest.mark.parametrize(
    ("options", "message"),
    [
      (StrandedOptions(company_id="x"), "--company must be a uuid"),
      (StrandedOptions(execute=True), "--execute needs --company <uuid>: the repair is decided one company at a time"),
      (StrandedOptions(execute=True, company_id=U1, actor_user_id="me"), "--execute needs --actor-user-id <uuid> (recorded in behandlingshistorik)"),
      (StrandedOptions(execute=True, company_id=U1, actor_user_id=U2), None),
    ],
  )
  def test_stranded_options_error(self, options: StrandedOptions, message: str | None) -> None:
    assert stranded_options_error(options) == message

  def test_command_refuses_execute_without_company(self) -> None:
    result = CliRunner().invoke(app, ["repair-stranded-categorized-transactions", "--execute"])
    assert result.exit_code == 1
    assert "--execute needs --company <uuid>" in result.output

  def test_summaries_sort_by_rows_and_name_lock_states_in_order(self) -> None:
    rows = [
      {"company_id": "a", "is_sandbox": False, "transaction_date": "2026-02-01", "lock_state": "open"},
      {"company_id": "b", "is_sandbox": False, "transaction_date": "2026-03-01", "lock_state": "open"},
      {"company_id": "b", "is_sandbox": False, "transaction_date": "2025-01-01", "lock_state": "closed"},
    ]
    summaries = summarize(rows)
    assert [(s.company_id, s.rows, s.first_date, s.last_date) for s in summaries] == [
      ("b", 2, "2025-01-01", "2026-03-01"),
      ("a", 1, "2026-02-01", "2026-02-01"),
    ]
    assert lock_line({"open": 1, "company_lock_date": 2, "closed": 3}) == "closed=3 company_lock_date=2 open=1"


# ── heal-twin-cash-accounts flow ─────────────────────────────────────────────────────────────────────────────────

asyncio_test = pytest.mark.asyncio


@asyncio_test
async def test_heal_dry_run_lists_every_company_with_twins(session: AsyncSession) -> None:
  w = await set_up(session)
  assert str(w.owner.company_id) in await companies_with_twins(session)
  cap = Capture()
  code = await run_heal_twins(
    session, HealOptions(env_file="prod.env", company_id=str(w.owner.company_id)), target="postgresql://u@h:5432/db", **flows(session, cap)
  )
  assert code == 0
  assert cap.lines[0] == "Target: postgresql://u@h:5432/db (prod.env)"
  assert cap.lines[1] == "Mode: dry run, nothing is written"
  assert f"\nCompany {w.owner.company_id}: 1 twin group(s), plan " in cap.text
  assert "  ledgers 1930 + 1931 (posted lines on: none)\n    keep 1930 (" in cap.text
  assert "    sync routing 1931 -> 1930" in cap.text
  assert f"    1931 ({w.twin_id}): deleted, 0 transaction(s) move, 0 stay" in cap.text
  assert cap.lines[-1] == "\n1 company(ies), 1 group(s) would be merged."
  assert "SE0000000000000000000001" not in cap.text
  assert cap.prompts == []


@asyncio_test
async def test_heal_execute_merges_after_the_typed_fingerprint_and_recovers_the_receipt(session: AsyncSession) -> None:
  w = await set_up(session)
  actor = str(await insert_user(session))
  from api.cash_accounts import service as cash_accounts_service

  fingerprint = (await cash_accounts_service.plan_cash_account_twins(session, w.owner.company_id))["fingerprint"]
  options = HealOptions(env_file="prod.env", company_id=str(w.owner.company_id), actor_user_id=actor, operation_id=w.operation_id, execute=True)

  # A wrong confirmation writes nothing.
  wrong = Capture(answer=f"MERGE {'0' * 64}")
  assert await run_heal_twins(session, options, target="t", **flows(session, wrong)) == 2
  assert wrong.prompts == [f'\nType "MERGE {fingerprint}" to merge these 1 group(s): ']
  assert wrong.lines[-1] == "Aborted, nothing written."
  assert wrong.commits == 0
  assert await scalar(session, "SELECT count(*) FROM cash_accounts WHERE company_id = :c", c=w.owner.company_id) == 2

  ok = Capture(answer=f"  MERGE {fingerprint}\n")
  assert await run_heal_twins(session, options, target="t", **flows(session, ok)) == 0
  assert ok.commits == 1 and ok.releases == 1
  assert f"Operation: {w.operation_id}. Retain this ID if the response is lost." in ok.lines
  assert "\nDone. After-state (dry run):" in ok.lines
  assert f"\nCompany {w.owner.company_id}: 0 twin group(s), plan " in ok.lines[-3]
  assert ok.lines[-2].startswith("Current verification: consistent (")
  assert await scalar(session, "SELECT count(*) FROM cash_accounts WHERE company_id = :c", c=w.owner.company_id) == 1
  actor_row = await scalar(session, "SELECT actor FROM processing_history WHERE event_id = :e", e=w.operation_id)
  assert actor_row["label"] == "heal-twin-cash-accounts script" and actor_row["id"] == actor

  # A retry with the same operation id reads the committed receipt instead of planning again.
  retry = Capture()
  assert await run_heal_twins(session, options, target="t", **flows(session, retry)) == 0
  assert retry.lines[2] == f"Committed receipt for operation {w.operation_id}:"
  assert retry.prompts == [] and retry.commits == 0


@asyncio_test
async def test_heal_nothing_to_merge(session: AsyncSession) -> None:
  owner = await seed_company(session)
  options = HealOptions(env_file="e", company_id=str(owner.company_id), actor_user_id=U1, operation_id=str(uuid4()), execute=True)
  cap = Capture()
  assert await run_heal_twins(session, options, target="t", **flows(session, cap)) == 0
  assert cap.lines[-2:] == ["\n1 company(ies), 0 group(s) would be merged.", "Nothing to merge."]
  assert cap.prompts == []


@asyncio_test
@pytest.mark.needs_stub("api.reports.service.report_historical_cash_twin_repairs")
async def test_heal_inspect_history_is_read_only(session: AsyncSession) -> None:
  owner = await seed_company(session)
  cap = Capture()
  code = await run_heal_twins(session, HealOptions(env_file="e", company_id=str(owner.company_id), inspect_history=True), target="t", **flows(session, cap))
  assert code == 0
  assert cap.lines[2] == "[]"
  assert cap.lines[3] == "0 historical event(s) inspected. This reports current consistency, not proof of an original commit."


# ── repair-stranded-categorized-transactions flow ────────────────────────────────────────────────────────────────


@asyncio_test
async def test_stranded_dry_run_breakdown_lists_locked_rows_apart(session: AsyncSession) -> None:
  owner = await seed_company(session)
  c, u = owner.company_id, owner.user_id
  await session.execute(text("UPDATE companies SET name = 'Strand AB' WHERE id = :c"), {"c": c})
  await insert_fiscal_period(session, u, c, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), is_closed=True)
  open_row = await insert_stranded(session, c, u, on=date(2026, 3, 10))
  await insert_stranded(session, c, u, on=date(2025, 3, 10))
  cap = Capture()
  code = await run_stranded_repair(session, StrandedOptions(company_id=str(c), verbose=True), target="postgresql://u@h:1/db", **flows(session, cap))
  assert code == 0
  assert cap.lines[3:9] == [
    "Env file    : (API settings)",
    "Database    : postgresql://u@h:1/db",
    f"Company     : {c}",
    "Locked rows : listed, left alone",
    "Mode        : DRY RUN (no writes)",
    "---------------------------------------------------------",
  ]
  assert "\nNon-sandbox companies: 1 rows in 1 companies" in cap.lines
  assert f"  {c}     1 rows  2026-03-10..2026-03-10  [open=1]  Strand AB" in cap.lines
  assert "\nSandbox companies (left to cleanup_sandbox_user): 0 rows in 0 companies" in cap.lines
  assert any(line.startswith("\n1 rows sit in locked/closed periods") for line in cap.lines)
  assert f"  {c}  {open_row}  2026-03-10  -100 SEK  expense_office  open" in cap.lines
  assert cap.lines[-1] == "\nDry run only. Re-run with --company <uuid> --actor-user-id <uuid> --execute to write."
  assert (await tx_state(session, open_row))["is_business"] is True


@asyncio_test
async def test_stranded_execute_resets_after_the_typed_count(session: AsyncSession) -> None:
  owner = await seed_company(session)
  c, u = owner.company_id, owner.user_id
  row = await insert_stranded(session, c, u)
  actor = str(uuid4())
  options = StrandedOptions(company_id=str(c), actor_user_id=actor, execute=True)

  wrong = Capture(answer="REPAIR 2")
  assert await run_stranded_repair(session, options, target="t", **flows(session, wrong)) == 2
  assert wrong.prompts == ['\nType "REPAIR 1" to reset these 1 rows to Att bokfora: ']
  assert (await tx_state(session, row))["is_business"] is True

  correlation = str(uuid4())
  ok = Capture(answer="REPAIR 1")
  assert await run_stranded_repair(session, options, target="t", correlation_id=correlation, **flows(session, ok)) == 0
  assert ok.commits == 1
  assert ok.lines[-2:] == [f"\nRepaired 1 rows (correlation {correlation}).", "Remaining stranded rows for this company: 0"]
  assert (await tx_state(session, row))["is_business"] is None
  event = (
    (await session.execute(text("SELECT correlation_id::text AS k, actor FROM processing_history WHERE aggregate_id = :id"), {"id": row})).mappings().one()
  )
  assert event["k"] == correlation
  assert event["actor"] == {"type": "user", "id": actor, "label": "api.cli banking repair-stranded-categorized-transactions (#2057)"}

  again = Capture()
  assert await run_stranded_repair(session, options, target="t", **flows(session, again)) == 0
  assert again.lines[-1] == "\nNothing to repair for this company."


@asyncio_test
async def test_stranded_execute_refuses_a_sandbox_company_without_the_flag(session: AsyncSession) -> None:
  owner = await seed_company(session)
  await session.execute(
    text("INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, true) ON CONFLICT (company_id) DO UPDATE SET is_sandbox = true"),
    {"u": owner.user_id, "c": owner.company_id},
  )
  row = await insert_stranded(session, owner.company_id, owner.user_id)
  options = StrandedOptions(company_id=str(owner.company_id), actor_user_id=U1, execute=True)
  cap = Capture(answer="REPAIR 1")
  assert await run_stranded_repair(session, options, target="t", **flows(session, cap)) == 1
  assert cap.errors == ["\nThis is a sandbox company. Pass --include-sandbox to repair it anyway."]
  assert cap.prompts == []
  assert (await tx_state(session, row))["is_business"] is True

  allowed = Capture(answer="REPAIR 1")
  assert (
    await run_stranded_repair(
      session, StrandedOptions(company_id=str(owner.company_id), actor_user_id=U1, execute=True, include_sandbox=True), target="t", **flows(session, allowed)
    )
    == 0
  )
  assert (await tx_state(session, row))["is_business"] is None
