"""scripts/undo-year-end-closing.ts as api.bookkeeping.year_end_undo and `api.cli bookkeeping undo-year-end-closing`,
against the database. Accounted had no test of the script itself (only of its gate, test_year_end_undo_gate.py).

Each case closes a real year with the ported year-end service (test_year_end_close.py's FY 2024, other modules'
stubs faked by year_end_fakes), then runs the undo. The script committed each step on its own; here `checkpoint` runs
the deferred checks a COMMIT would (commit_checks), and the test's transaction is rolled back at the end.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import year_end_service
from api.bookkeeping.year_end_undo import UndoBlockedError, UndoOutput, undo_year_end_closing
from api.cli.bookkeeping import app
from api.models.user import User
from api.tests.bookkeeping.test_year_end_close import year_2024
from api.tests.bookkeeping.year_end_fakes import install_year_end_fakes
from api.tests.fixtures.pg import Line, Seeded, commit_checks, insert_posted_journal_entry
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from typer.testing import CliRunner

HASH = "a" * 64


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  install_year_end_fakes(monkeypatch)


class Out:
  def __init__(self) -> None:
    self.logs: list[str] = []
    self.warns: list[str] = []

  @property
  def output(self) -> UndoOutput:
    return UndoOutput(log=self.logs.append, warn=self.warns.append)


async def closed_year(session: AsyncSession, user: User, company: UUID) -> tuple[Seeded, dict[str, Any]]:
  s = await year_2024(session, user, company)
  result = await year_end_service.execute_year_end_closing(session, company, user.id, str(s.fiscal_period_id))
  await commit_checks(session)
  return s, result


async def run(session: AsyncSession, s: Seeded, *, commit: bool, out: Out | None = None, user_id: str | None = None) -> Any:
  async def checkpoint() -> None:
    await commit_checks(session)

  return await undo_year_end_closing(
    session,
    company_id=str(s.company_id),
    period_id=str(s.fiscal_period_id),
    user_id=user_id,
    commit=commit,
    checkpoint=checkpoint,
    out=(out or Out()).output,
  )


async def period(session: AsyncSession, period_id: Any) -> Any:
  return (await session.execute(text("SELECT * FROM fiscal_periods WHERE id = CAST(:p AS uuid)"), {"p": str(period_id)})).mappings().one()


async def statuses(session: AsyncSession, company: UUID) -> dict[str, str]:
  rows = (
    await session.execute(text("SELECT source_type, status FROM journal_entries WHERE company_id = :c AND source_type <> 'storno'"), {"c": company})
  ).all()
  return {source_type: status for source_type, status in rows if source_type != "manual"}


async def booked(session: AsyncSession, period_id: Any) -> dict[str, float]:
  """Per account, the net of every booked verifikat (a reversed original and its posted storno both count)."""
  rows = (
    await session.execute(
      text("""
        SELECT l.account_number, SUM(l.debit_amount - l.credit_amount)
          FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
         WHERE e.fiscal_period_id = CAST(:p AS uuid) AND e.status IN ('posted', 'reversed')
         GROUP BY 1 ORDER BY 1
      """),
      {"p": str(period_id)},
    )
  ).all()
  return {account: float(net) for account, net in rows}


async def insert_version(session: AsyncSession, s: Seeded, number: int, status: str) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO annual_report_versions (company_id, fiscal_period_id, version_number, schema_version, framework, report_data, content_hash,
                                            status, finalized_at)
        VALUES (:c, :p, :n, '1', 'k2', '{}'::jsonb, :h, :status, CASE WHEN :status = 'draft' THEN NULL ELSE now() END)
        RETURNING id
      """),
      {"c": s.company_id, "p": s.fiscal_period_id, "n": number, "h": HASH, "status": status},
    )
  ).scalar_one()


async def insert_signature_request(session: AsyncSession, s: Seeded, version_id: UUID | None, status: str = "pending") -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO arsredovisning_signature_requests (company_id, fiscal_period_id, role, signer_name, status, signed_at, annual_report_version_id,
                                                       signing_method, evidence_recorded_at, evidence_reference)
        VALUES (:c, :p, 'styrelseledamot', 'Anna Andersson', :status, CASE WHEN :status = 'signed' THEN now() END, :v,
                CASE WHEN :status = 'signed' THEN 'paper_original' END, CASE WHEN :status = 'signed' THEN now() END,
                CASE WHEN :status = 'signed' THEN 'archive:signed-original-1' END)
        RETURNING id
      """),
      {"c": s.company_id, "p": s.fiscal_period_id, "status": status, "v": version_id},
    )
  ).scalar_one()


@pytest.mark.asyncio
class TestUndoYearEndClosing:
  async def test_dry_run_reports_the_plan_and_changes_nothing(self, session: AsyncSession, user: User, company: UUID) -> None:
    s, closed = await closed_year(session, user, company)
    before = dict(await period(session, s.fiscal_period_id))
    out = Out()
    result = await run(session, s, commit=False, out=out)

    assert result.committed is False
    assert dict(await period(session, s.fiscal_period_id)) == before
    assert await statuses(session, company) == {"year_end": "posted", "opening_balance": "posted", "result_appropriation": "posted"}
    assert out.logs[0] == "Period: FY 2024 (2024-01-01 - 2024-12-31)"
    assert out.logs[1] == 'Closing entry: I1 2024-12-31 "Årsbokslut FY 2024" [year_end/posted]'
    assert out.logs[2] == "Next period: Räkenskapsår 2025 (2025-01-01 - 2025-12-31)"
    assert out.logs[-8:] == [
      "\nDry run only. Planned actions:",
      f'  1. Storno {closed["resultAppropriationEntry"]["voucher_series"]}{closed["resultAppropriationEntry"]["voucher_number"]} 2025-01-01 '
      + '"Omföring av föregående års resultat (2099 → 2098)" [result_appropriation/posted]',
      f'  2. Storno {closed["openingBalanceEntry"]["voucher_series"]}{closed["openingBalanceEntry"]["voucher_number"]} 2025-01-01 '
      + '"Ingående balans Räkenskapsår 2025" [opening_balance/posted] (clears IB link + flag on next period)',
      "  3. Reset next period continuity_verified to NULL",
      "  4. Reopen FY 2024: is_closed=false, closed_at=null, locked_at=null",
      '  5. Storno I1 2024-12-31 "Årsbokslut FY 2024" [year_end/posted]',
      "  6. Clear closing_entry_id on the reopened period (+ audit_log)",
      "Re-run with --commit to apply.",
    ]
    assert f"Attribution user: {user.id}" in out.logs
    assert out.warns == []

  async def test_commit_reverses_the_three_entries_reopens_the_period_and_writes_the_audit_row(self, session: AsyncSession, user: User, company: UUID) -> None:
    s, closed = await closed_year(session, user, company)
    closed_period = await period(session, s.fiscal_period_id)
    next_id = closed["nextPeriod"]["id"]
    out = Out()
    result = await run(session, s, commit=True, out=out)

    assert result.committed is True
    assert len(result.storno_ids) == 3
    assert await statuses(session, company) == {"year_end": "reversed", "opening_balance": "reversed", "result_appropriation": "reversed"}
    reopened = await period(session, s.fiscal_period_id)
    assert (reopened["is_closed"], reopened["closed_at"], reopened["locked_at"], reopened["closing_entry_id"]) == (False, None, None, None)
    nxt = await period(session, next_id)
    assert (nxt["opening_balance_entry_id"], nxt["opening_balances_set"], nxt["continuity_verified"]) == (None, False, None)
    # Back to the state before "Verkställ bokslut": the year's result sits in class 3-8 again, the new year is empty.
    assert await booked(session, s.fiscal_period_id) == {"1930": 6000, "2099": 0, "3001": -10000, "5010": 4000}
    assert await booked(session, next_id) == {"1930": 0, "2098": 0, "2099": 0}

    audit = (
      (
        await session.execute(
          text("""
            SELECT user_id, action, table_name, record_id, description, old_state, new_state FROM audit_log
             WHERE company_id = :c AND description LIKE 'Administrative year-end undo%'
          """),
          {"c": company},
        )
      )
      .mappings()
      .one()
    )
    assert (audit["user_id"], audit["action"], audit["table_name"], audit["record_id"]) == (user.id, "UPDATE", "fiscal_periods", s.fiscal_period_id)
    assert audit["description"] == (
      "Administrative year-end undo: period reopened (FY 2024, 2024-01-01 to 2024-12-31); "
      + f"closing entry I1 reversed by storno {out.logs[out.logs.index('Reversing closing entry…') + 1].removeprefix('  posted storno ')} "
      + "and detached; auto-generated new-year entries reversed on user request."
    )
    assert audit["old_state"]["is_closed"] is True
    assert audit["old_state"]["closing_entry_id"] == str(closed_period["closing_entry_id"])
    assert audit["old_state"]["locked_at"] is not None
    assert audit["new_state"] == {
      "is_closed": False,
      "closed_at": None,
      "locked_at": None,
      "closing_entry_id": None,
      "superseded_annual_report_version_ids": [],
      "voided_signature_request_ids": [],
    }
    assert out.logs[-1] == "\nDone. The period is open again; the dispositions/preview step can be re-run."
    # The run is the service role's: the triggers' own audit rows record the system actor of the script.
    trigger_rows = (
      await session.execute(
        text("""
          SELECT DISTINCT actor_type, actor_label FROM audit_log
           WHERE company_id = :c AND table_name = 'fiscal_periods' AND record_id = :p AND description IS DISTINCT FROM :d
             AND actor_label = 'cli:undo-year-end-closing'
        """),
        {"c": company, "p": s.fiscal_period_id, "d": audit["description"]},
      )
    ).all()
    assert [(r[0], r[1]) for r in trigger_rows] == [("system", "cli:undo-year-end-closing")]

  async def test_a_second_run_finds_nothing_left_to_undo(self, session: AsyncSession, user: User, company: UUID) -> None:
    s, _ = await closed_year(session, user, company)
    await run(session, s, commit=True)
    with pytest.raises(UndoBlockedError, match=r"^period has no closing_entry_id: nothing to undo$"):
      await run(session, s, commit=True)

  async def test_resumes_after_the_reopen_when_the_closing_storno_already_landed(self, session: AsyncSession, user: User, company: UUID) -> None:
    # A run that died after the closing storno but before the detach: the period is open, the closing entry reversed
    # and still linked. The re-run skips the reopen and the storno and finishes.
    s, _ = await closed_year(session, user, company)
    from api.bookkeeping.engine import reverse_entry

    closing_id = str((await period(session, s.fiscal_period_id))["closing_entry_id"])
    await session.execute(text("UPDATE fiscal_periods SET is_closed = false, closed_at = NULL, locked_at = NULL WHERE id = :p"), {"p": s.fiscal_period_id})
    await reverse_entry(session, company, user.id, closing_id)
    await commit_checks(session)

    out = Out()
    result = await run(session, s, commit=True, out=out)
    assert "  note: period is not closed (resuming a partial undo, or year-end failed midway)" in out.warns
    assert "Period already open (resume): skipping reopen" in out.logs
    assert "Closing entry already reversed (resume): skipping storno" in out.logs
    assert len(result.storno_ids) == 2
    assert (await period(session, s.fiscal_period_id))["closing_entry_id"] is None

  async def test_supersedes_a_ready_for_signature_version_and_voids_its_pending_requests(self, session: AsyncSession, user: User, company: UUID) -> None:
    s, _ = await closed_year(session, user, company)
    version = await insert_version(session, s, 1, "ready_for_signature")
    request = await insert_signature_request(session, s, version)
    out = Out()
    result = await run(session, s, commit=True, out=out)

    assert result.superseded_version_ids == [str(version)]
    status = (await session.execute(text("SELECT status FROM annual_report_versions WHERE id = :v"), {"v": version})).scalar_one()
    assert status == "superseded"
    # The request is left pending (not 'declined': nobody refused to sign), on a version that can no longer be signed.
    assert (await session.execute(text("SELECT status FROM arsredovisning_signature_requests WHERE id = :r"), {"r": request})).scalar_one() == "pending"
    assert "Superseded årsredovisning version(s) 1; 1 pending signature request(s) voided" in out.logs
    new_state = (
      await session.execute(text("SELECT new_state FROM audit_log WHERE company_id = :c AND description LIKE 'Administrative year-end undo%'"), {"c": company})
    ).scalar_one()
    assert new_state["superseded_annual_report_version_ids"] == [str(version)]
    assert new_state["voided_signature_request_ids"] == [str(request)]

  @behind_pin("files", "scripts/undo-year-end-closing.ts", "a BankID signature needs its evidence")
  async def test_refuses_once_a_signer_has_signed(self, session: AsyncSession, user: User, company: UUID) -> None:
    s, _ = await closed_year(session, user, company)
    version = await insert_version(session, s, 1, "ready_for_signature")
    await insert_signature_request(session, s, version, status="signed")
    with pytest.raises(UndoBlockedError, match=r"^1 årsredovisning signature\(s\) already signed for this period: refuse to reopen$"):
      await run(session, s, commit=True)
    assert (await period(session, s.fiscal_period_id))["is_closed"] is True

  async def test_refuses_once_a_submission_exists(self, session: AsyncSession, user: User, company: UUID) -> None:
    s, _ = await closed_year(session, user, company)
    await session.execute(
      text("INSERT INTO arsredovisning_submissions (company_id, fiscal_period_id, taxonomy_version, entry_point) VALUES (:c, :p, '2024-09-12', 'k2')"),
      {"c": company, "p": s.fiscal_period_id},
    )
    with pytest.raises(UndoBlockedError, match=r"^an årsredovisning submission exists for this period \(status: draft\): refuse to reopen$"):
      await run(session, s, commit=False)

  async def test_refuses_while_the_company_lock_date_covers_the_period_end(self, session: AsyncSession, user: User, company: UUID) -> None:
    s, _ = await closed_year(session, user, company)
    await session.execute(
      text("""
        INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, DATE '2024-12-31')
        ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through
      """),
      {"c": company, "u": user.id},
    )
    with pytest.raises(UndoBlockedError, match=r"^company lock date 2024-12-31 covers the period end: clear it first$"):
      await run(session, s, commit=True)

  async def test_refuses_while_the_next_period_is_locked(self, session: AsyncSession, user: User, company: UUID) -> None:
    s, closed = await closed_year(session, user, company)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = CAST(:p AS uuid)"), {"p": closed["nextPeriod"]["id"]})
    with pytest.raises(UndoBlockedError, match=r"^next period is locked: unlock it first$"):
      await run(session, s, commit=True)

  async def test_refuses_a_period_without_a_closing_entry(self, session: AsyncSession, user: User, company: UUID) -> None:
    s = await year_2024(session, user, company)
    with pytest.raises(UndoBlockedError, match=r"^period has no closing_entry_id: nothing to undo$"):
      await run(session, s, commit=False)

  async def test_notes_other_posted_entries_in_the_next_period_without_blocking(self, session: AsyncSession, user: User, company: UUID) -> None:
    s, closed = await closed_year(session, user, company)
    nxt = Seeded(s.user_id, s.company_id, UUID(closed["nextPeriod"]["id"]))
    await insert_posted_journal_entry(
      session, nxt, voucher_number=10, entry_date=date(2025, 2, 1), lines=(Line("1930", debit_amount=500), Line("3001", credit_amount=500))
    )
    out = Out()
    await run(session, s, commit=False, out=out)
    assert any(w.startswith("  note: next period has other posted entries, e.g. A10 2025-02-01") for w in out.warns)

  async def test_attributes_to_an_explicit_user(self, session: AsyncSession, user: User, company: UUID) -> None:
    s, _ = await closed_year(session, user, company)
    out = Out()
    await run(session, s, commit=False, out=out, user_id="00000000-0000-0000-0000-000000000001")
    assert "Attribution user: 00000000-0000-0000-0000-000000000001" in out.logs


class TestUndoCommand:
  def test_commit_requires_the_confirm_url_to_restate_the_target(self) -> None:
    runner = CliRunner()
    res = runner.invoke(
      app,
      ["undo-year-end-closing", "--company-id", "00000000-0000-0000-0000-000000000001", "--period-id", "00000000-0000-0000-0000-000000000002", "--commit"],
    )
    assert res.exit_code == 1
    assert "--commit requires --confirm-url to exactly match the target database." in res.output
    assert "confirm-url: (missing)" in res.output

  def test_requires_the_company_and_the_period(self) -> None:
    res = CliRunner().invoke(app, ["undo-year-end-closing", "--company-id", "00000000-0000-0000-0000-000000000001"])
    assert res.exit_code == 1
    assert res.output.startswith("Usage: --company-id <uuid> --period-id <uuid>")

  def test_a_dry_run_through_the_command_connects_and_reports_a_blocker(self) -> None:
    # Read-only (no --commit): the command opens its own engine on the settings' database and rolls back.
    res = CliRunner().invoke(
      app, ["undo-year-end-closing", "--company-id", "00000000-0000-0000-0000-000000000001", "--period-id", "00000000-0000-0000-0000-000000000002"]
    )
    assert res.exit_code == 1
    assert res.output.startswith("Mode: dry-run   target: postgresql://")
    assert "BLOCKED: fiscal period not found: JSON object requested, multiple (or no) rows returned" in res.output
