"""Port of tests/pg/support-remove-undone-sie-import.pg.test.ts (migration 20261120140000, crm#1954): a support
operation removes an undone SIE import and its stornos and gives the replacement import its old-system voucher numbers
back. Accounted's founder exception to Hard Rules 1 and 4, ported on the user's approval (RULINGS 16).

The scenario is the case itself: a partial import of 400 verifikat (A1-A400), its undo (400 stornos, A401-A800), the
full import of 558 (A801-A1358, source numbers 1-558, no source series), and the year locked after the import.
Accounted built it through the SIE job RPCs (start_sie_import_job ... undo_sie_import_chunk); those are import_export
python_service functions not yet ported, so the same rows are seeded directly, set-based: the import headers, each
verifikat posted with its lines, each storno posted against its original, the original flipped to reversed, the
sequence at 1358, the year locked. Each test gets the scenario in its own rolled-back transaction.

support_remove_undone_sie_import is a Python service (api.bookkeeping.support_sie_removal, reached through the engine),
so the cases call api.bookkeeping.engine.support_remove_undone_sie_import where the TS called the RPC as the service
role. Role cases: the grant half of "is the service role's alone" is dropped under PLAN 4.1 step 4 (no roles, no
grants), and its second-path half becomes "no SQL function of that name is left" (DECISIONS 2026-11-16, auth.tests.01).
"The service role cannot set the renumber flag itself" relied on current_user being the SQL function's owner; with the
function in Python the flag is the gate, so that refusal is a strict xfail with Accounted's expected value (DECISIONS
2026-12-05, FOLLOWUPS).

TestTriggerBranches adds the integrity cases for the three changed trigger functions (CLAUDE.md DoD 2): each bypass
holds only for the import the setting names, for the one change it allows.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.service import commit_journal_entry
from api.bookkeeping.support_sie_removal import SieRemovalError
from api.common.db import sanctioned
from api.tests.fixtures.pg import commit_checks, insert_company, insert_company_member, insert_fiscal_period, insert_user, refused, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PARTIAL = 400
FULL = 558
REASON = "The first import was partial; the books should read as in the previous system."
ACTOR = "Anna in support"


class Case:
  def __init__(self, company: UUID, actor: UUID, period: UUID, partial: UUID, full: UUID) -> None:
    self.company, self.actor, self.period, self.partial, self.full = company, actor, period, partial, full


async def _import_header(session: AsyncSession, case_company: UUID, actor: UUID, period: UUID, filename: str, file_hash: str, state: str) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO sie_imports
      (company_id, user_id, filename, file_hash, sie_type, status, fiscal_period_id, fiscal_year_start, fiscal_year_end,
       job_kind, job_state, job_phase, imported_at)
    VALUES (:c, :u, :filename, :hash, 4, CASE WHEN :state = 'undone' THEN 'undone' ELSE 'completed' END, :fp,
            '2025-05-01', '2026-04-30', 'import', :state, CASE WHEN :state = 'undone' THEN 'undo' ELSE 'finalize' END, now())
    RETURNING id
    """,
    c=case_company,
    u=actor,
    filename=filename,
    hash=file_hash,
    state=state,
    fp=period,
  )


async def _import_vouchers(session: AsyncSession, case: Case, batch: UUID, count: int, first_number: int) -> None:
  """Source vouchers 1..count of one import, posted as A<first_number>..: voucher n has its own amount, 100 + n."""
  params = {"c": case.company, "u": case.actor, "fp": case.period, "b": batch, "n": count, "first": first_number}
  await session.execute(
    text("""
      INSERT INTO journal_entries
        (user_id, company_id, fiscal_period_id, voucher_series, voucher_number, entry_date, description, source_type,
         status, import_batch_id, source_ordinal, source_content_hash, source_voucher_number)
      SELECT :u, :c, :fp, 'A', CAST(:first AS integer) + n - 1, DATE '2025-05-01' + (n - 1) % 365, 'Synthetic voucher ' || n, 'import',
             'draft', :b, n - 1, repeat('a', 64), n
        FROM generate_series(1, CAST(:n AS integer)) n
    """),
    params,
  )
  await session.execute(
    text("""
      INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, sort_order, dimensions)
      SELECT j.id, v.account, v.debit, v.credit, v.sort, '{}'::jsonb
        FROM journal_entries j
        CROSS JOIN LATERAL (VALUES ('1930', 100 + j.source_voucher_number, 0, 0), ('3001', 0, 100 + j.source_voucher_number, 1))
             AS v(account, debit, credit, sort)
       WHERE j.import_batch_id = :b
    """),
    {"b": batch},
  )
  await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE import_batch_id = :b"), {"b": batch})
  await commit_checks(session)


async def _undo(session: AsyncSession, case: Case) -> None:
  """The batch undo: one posted storno per verifikat of the partial import (A401-A800), the original reversed."""
  await session.execute(
    text("""
      INSERT INTO journal_entries
        (user_id, company_id, fiscal_period_id, voucher_series, voucher_number, entry_date, description, source_type,
         status, reverses_id)
      SELECT o.user_id, o.company_id, o.fiscal_period_id, 'A', :partial + o.voucher_number, o.entry_date,
             'Storno: ' || o.description, 'storno', 'draft', o.id
        FROM journal_entries o WHERE o.import_batch_id = :b
    """),
    {"b": case.partial, "partial": PARTIAL},
  )
  await session.execute(
    text("""
      INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, sort_order, dimensions)
      SELECT s.id, l.account_number, l.credit_amount, l.debit_amount, l.sort_order, l.dimensions
        FROM journal_entries s
        JOIN journal_entry_lines l ON l.journal_entry_id = s.reverses_id
       WHERE s.company_id = :c AND s.source_type = 'storno'
    """),
    {"c": case.company},
  )
  await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE company_id = :c AND source_type = 'storno'"), {"c": case.company})
  await commit_checks(session)
  await session.execute(
    text("""
      UPDATE journal_entries o SET status = 'reversed', reversed_by_id = s.id
        FROM journal_entries s
       WHERE s.reverses_id = o.id AND s.source_type = 'storno' AND o.import_batch_id = :b
    """),
    {"b": case.partial},
  )


@pytest_asyncio.fixture
async def case(session: AsyncSession) -> Case:
  actor = await insert_user(session)
  company = await insert_company(session, actor, name="Synthetic Migration AB")
  await insert_company_member(session, company, actor, "owner")
  period = await insert_fiscal_period(session, actor, company, name="2025/26", period_start=date(2025, 5, 1), period_end=date(2026, 4, 30))
  partial = await _import_header(session, company, actor, period, "partial.se", "a" * 64, "completed")
  full = await _import_header(session, company, actor, period, "full.se", "b" * 64, "completed")
  c = Case(company, actor, period, partial, full)
  await _import_vouchers(session, c, partial, PARTIAL, 1)
  await _undo(session, c)
  await session.execute(text("UPDATE sie_imports SET job_state = 'undone', job_phase = 'undo', status = 'undone' WHERE id = :id"), {"id": partial})
  await _import_vouchers(session, c, full, FULL, PARTIAL * 2 + 1)
  await session.execute(
    text("INSERT INTO voucher_sequences (user_id, company_id, fiscal_period_id, voucher_series, last_number) VALUES (:u, :c, :fp, 'A', :n)"),
    {"u": actor, "c": company, "fp": period, "n": PARTIAL * 2 + FULL},
  )
  # The importer locks the year right after the import.
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": period})
  return c


async def remove(session: AsyncSession, case: Case, import_id: UUID, dry_run: bool | None = None, reason: str = REASON, actor: str = ACTOR) -> dict[str, Any]:
  if dry_run is None:
    return await engine.support_remove_undone_sie_import(session, case.company, import_id, reason, actor)
  return await engine.support_remove_undone_sie_import(session, case.company, import_id, reason, actor, dry_run)


async def refusal(session: AsyncSession, case: Case, import_id: UUID, dry_run: bool | None = None, reason: str = REASON, actor: str = ACTOR) -> str:
  try:
    await remove(session, case, import_id, dry_run, reason, actor)
  except RpcError as e:
    return e.message
  return "no refusal"


async def ledger(session: AsyncSession, case: Case) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT id, voucher_series, voucher_number, source_type, status, import_batch_id, source_voucher_number
        FROM journal_entries
       WHERE company_id = :c AND fiscal_period_id = :fp
       ORDER BY voucher_series, voucher_number
    """),
    {"c": case.company, "fp": case.period},
  )
  return [dict(r) for r in rows.mappings()]


async def balances(session: AsyncSession, case: Case) -> list[tuple[str, str]]:
  rows = await session.execute(
    text("""
      SELECT l.account_number, round(sum(l.debit_amount - l.credit_amount), 2)::text AS net
        FROM journal_entry_lines l
        JOIN journal_entries e ON e.id = l.journal_entry_id
       WHERE e.company_id = :c AND e.fiscal_period_id = :fp AND e.status IN ('posted', 'reversed')
       GROUP BY l.account_number
      HAVING round(sum(l.debit_amount - l.credit_amount), 2) <> 0
       ORDER BY l.account_number
    """),
    {"c": case.company, "fp": case.period},
  )
  return [(r[0], r[1]) for r in rows]


async def last_number(session: AsyncSession, case: Case) -> int:
  return await scalar(
    session,
    "SELECT last_number FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = :fp AND voucher_series = 'A'",
    c=case.company,
    fp=case.period,
  )


async def commit_manual_voucher(session: AsyncSession, case: Case) -> int:
  """A manual verifikat committed through commit_journal_entry, the year unlocked around it."""
  await session.execute(text("UPDATE fiscal_periods SET locked_at = NULL WHERE id = :id"), {"id": case.period})
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries (id, company_id, user_id, fiscal_period_id, voucher_series, voucher_number, entry_date, description, source_type, status)
      VALUES (:id, :c, :u, :fp, 'A', 0, '2026-04-30', 'Manual voucher', 'manual', 'draft')
    """),
    {"id": entry_id, "c": case.company, "u": case.actor, "fp": case.period},
  )
  await session.execute(
    text("""
      INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, sort_order)
      VALUES (:id, '1930', 50, 0, 0), (:id, '3001', 0, 50, 1)
    """),
    {"id": entry_id},
  )
  result = await commit_journal_entry(session, case.company, entry_id)
  await commit_checks(session)
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": case.period})
  return int(result["voucher_number"])


class TestSupportRemoveUndoneSieImport:
  async def test_starts_from_the_case(self, session: AsyncSession, case: Case) -> None:
    rows = await ledger(session, case)
    assert len(rows) == PARTIAL * 2 + FULL
    assert all(r["status"] == "reversed" and r["import_batch_id"] == case.partial for r in rows[:PARTIAL])
    assert all(r["source_type"] == "storno" and r["status"] == "posted" for r in rows[PARTIAL : PARTIAL * 2])
    assert all(r["import_batch_id"] == case.full and r["voucher_number"] - PARTIAL * 2 == r["source_voucher_number"] for r in rows[PARTIAL * 2 :])
    assert await last_number(session, case) == PARTIAL * 2 + FULL

  async def test_no_sql_function_is_left_to_call(self, session: AsyncSession) -> None:
    # "is the service role's alone": with no roles or grants (PLAN 4.1 step 4), the gate is that no SQL path exists.
    assert await scalar(session, "SELECT to_regprocedure('public.support_remove_undone_sie_import(uuid,uuid,text,text,boolean)')") is None

  async def test_is_a_dry_run_by_default(self, session: AsyncSession, case: Case) -> None:
    before = await ledger(session, case)
    receipt = await remove(session, case, case.partial)
    assert receipt["ok"] is True
    assert receipt["dry_run"] is True
    assert receipt["import_id"] == str(case.partial)
    assert receipt["filename"] == "partial.se"
    assert receipt["removed"] == {"imported_verifikat": PARTIAL, "stornos": PARTIAL, "verifikat": PARTIAL * 2, "lines": PARTIAL * 4}
    assert receipt["reason"] == REASON
    assert receipt["actor_label"] == f"Support: {ACTOR}"
    assert receipt["removed_at"] is None
    assert len(receipt["series"]) == 1
    expected = {
      "series": "A",
      "mode": "renumber",
      "not_renumbered_because": None,
      "removed_numbers": [{"from": 1, "to": PARTIAL * 2}],
      "replacement_import_id": str(case.full),
      "renumbered": FULL,
      "renumbered_from": {"from": PARTIAL * 2 + 1, "to": PARTIAL * 2 + FULL},
      "renumbered_to": {"from": 1, "to": FULL},
      "last_number_before": PARTIAL * 2 + FULL,
      "last_number_after": FULL,
      "gap_explanations": [],
    }
    assert {k: receipt["series"][0][k] for k in expected} == expected
    assert await ledger(session, case) == before
    assert await last_number(session, case) == PARTIAL * 2 + FULL
    assert await scalar(session, "SELECT coalesce(job_result ? 'support_removal', false) FROM sie_imports WHERE id = :id", id=case.partial) is False

  async def test_removes_the_undone_import_and_restores_the_previous_numbers(self, session: AsyncSession, case: Case) -> None:
    before = await ledger(session, case)
    removed_ids = [r["id"] for r in before if r["import_batch_id"] == case.partial or r["source_type"] == "storno"]
    assert len(removed_ids) == PARTIAL * 2
    balances_before = await balances(session, case)
    locked_at = await scalar(session, "SELECT locked_at FROM fiscal_periods WHERE id = :id", id=case.period)

    receipt = await remove(session, case, case.partial, False)
    assert receipt["dry_run"] is False
    assert isinstance(receipt["removed_at"], str)
    assert (receipt["series"][0]["mode"], receipt["series"][0]["renumbered"], receipt["series"][0]["last_number_after"]) == ("renumber", FULL, FULL)

    # 558 left, A1-A558, each on its source number; no storno, nothing of the undone import.
    after = await ledger(session, case)
    assert len(after) == FULL
    assert [r["voucher_number"] for r in after] == list(range(1, FULL + 1))
    assert all(r["voucher_number"] == r["source_voucher_number"] and r["import_batch_id"] == case.full and r["status"] == "posted" for r in after)
    assert not any(r["source_type"] == "storno" for r in after)

    # Every account balance of the year is what it was; the year stays locked.
    assert await balances(session, case) == balances_before
    period_after = (await session.execute(text("SELECT locked_at, is_closed FROM fiscal_periods WHERE id = :id"), {"id": case.period})).one()
    assert (period_after.locked_at, period_after.is_closed) == (locked_at, False)

    # The counter continues after A558: the next verifikat is A559.
    assert await last_number(session, case) == FULL
    assert (
      await scalar(session, "SELECT count(*) FROM voucher_gap_explanations WHERE company_id = :c AND fiscal_period_id = :fp", c=case.company, fp=case.period)
      == 0
    )

    # The audit trail: every deleted verifikat, every renumbered one, one summary row.
    label = f"Support: {ACTOR}"
    deleted = await session.execute(
      text("""
        SELECT count(*) FROM audit_log
         WHERE company_id = :c AND table_name = 'journal_entries' AND action = 'DELETE' AND record_id = ANY (CAST(:ids AS uuid[]))
           AND actor_type = 'system' AND actor_label = :label
      """),
      {"c": case.company, "ids": [str(i) for i in removed_ids], "label": label},
    )
    assert deleted.scalar_one() == PARTIAL * 2
    renumbered = await scalar(
      session,
      """
      SELECT count(*) FROM audit_log
       WHERE company_id = :c AND table_name = 'journal_entries' AND action = 'UPDATE'
         AND (old_state ->> 'voucher_number') <> (new_state ->> 'voucher_number')
         AND actor_type = 'system' AND actor_label = :label
      """,
      c=case.company,
      label=label,
    )
    assert renumbered == FULL
    summary = (
      (
        await session.execute(
          text("""
            SELECT action, actor_type, actor_label, new_state, description FROM audit_log
             WHERE company_id = :c AND table_name = 'sie_imports' AND record_id = :id AND actor_type = 'system'
          """),
          {"c": case.company, "id": case.partial},
        )
      )
      .mappings()
      .all()
    )
    assert len(summary) == 1
    assert (summary[0]["action"], summary[0]["actor_label"]) == ("UPDATE", label)
    assert summary[0]["new_state"]["filename"] == "partial.se"
    assert summary[0]["new_state"]["reason"] == REASON
    assert summary[0]["new_state"]["removed"]["verifikat"] == PARTIAL * 2
    assert "partial.se" in summary[0]["description"]

    # The undone import stays in the history, marked removed with its receipt.
    job = (
      await session.execute(text("SELECT job_state, job_result -> 'support_removal' AS removal FROM sie_imports WHERE id = :id"), {"id": case.partial})
    ).one()
    assert job.job_state == "undone"
    assert (job.removal["dry_run"], job.removal["removed_at"], job.removal["filename"]) == (False, receipt["removed_at"], "partial.se")

    # A second call is refused.
    assert "SIE_REMOVAL_ALREADY_REMOVED" in await refusal(session, case, case.partial, False)

    assert await commit_manual_voucher(session, case) == FULL + 1

  async def test_the_bypass_does_not_outlive_the_call(self, session: AsyncSession, case: Case) -> None:
    await remove(session, case, case.partial, False)
    first, second = (await ledger(session, case))[:2]

    # After the call: ordinary changes are refused as before.
    async with refused(session, "Cannot modify a posted journal entry"):
      await session.execute(text("UPDATE journal_entries SET description = 'Changed' WHERE id = :id"), {"id": first["id"]})
    async with refused(session, "Cannot modify a posted journal entry"):
      await session.execute(text("UPDATE journal_entries SET voucher_number = 9000 WHERE id = :id"), {"id": first["id"]})
    async with refused(session, "Cannot delete journal entries"):
      await session.execute(text("DELETE FROM journal_entries WHERE id = :id"), {"id": first["id"]})

    # Even with the flags set, a posted verifikat of the import is not deletable.
    async with refused(session, "SIE batch entries cannot be deleted"):
      await session.execute(
        text("SELECT set_config('gnubok.allow_delete', 'true', true), set_config('gnubok.support_sie_removal', :b, true)"), {"b": str(case.full)}
      )
      await session.execute(text("DELETE FROM journal_entries WHERE id = :id"), {"id": second["id"]})

    after = await ledger(session, case)
    assert [r["voucher_number"] for r in after[:2]] == [1, 2]

  @pytest.mark.xfail(
    strict=True,
    reason="Accounted refused the renumber flag outside the SECURITY DEFINER function (current_user its owner); in Fortknox the "
    + "function is Python and the flag set through sanctioned() is the gate (DECISIONS 2026-12-05, FOLLOWUPS)",
  )
  async def test_a_direct_writer_cannot_set_the_renumber_flag_itself(self, session: AsyncSession, case: Case) -> None:
    await remove(session, case, case.partial, False)
    first = (await ledger(session, case))[0]
    async with refused(session, "Cannot modify a posted journal entry"):
      await session.execute(text("SELECT set_config('gnubok.support_sie_renumber', :b, true)"), {"b": str(case.full)})
      await session.execute(text("UPDATE journal_entries SET voucher_number = 9000 WHERE id = :id"), {"id": first["id"]})

  async def test_explains_the_freed_numbers_as_a_gap_when_another_verifikat_shares_the_series(self, session: AsyncSession, case: Case) -> None:
    assert await commit_manual_voucher(session, case) == PARTIAL * 2 + FULL + 1
    balances_before = await balances(session, case)

    receipt = await remove(session, case, case.partial, False)
    assert len(receipt["series"]) == 1
    plan = receipt["series"][0]
    assert {k: plan[k] for k in ("mode", "not_renumbered_because", "renumbered", "last_number_before", "last_number_after", "gap_explanations")} == {
      "mode": "gap_explanations",
      "not_renumbered_because": "other_verifikat_in_series",
      "renumbered": 0,
      "last_number_before": PARTIAL * 2 + FULL + 1,
      "last_number_after": PARTIAL * 2 + FULL + 1,
      "gap_explanations": [{"gap_start": 1, "gap_end": PARTIAL * 2}],
    }

    after = await ledger(session, case)
    assert len(after) == FULL + 1
    assert after[0]["voucher_number"] == PARTIAL * 2 + 1
    assert after[-1]["voucher_number"] == PARTIAL * 2 + FULL + 1
    assert await balances(session, case) == balances_before
    assert await last_number(session, case) == PARTIAL * 2 + FULL + 1
    rows = (
      await session.execute(
        text("SELECT gap_start, gap_end, explanation FROM voucher_gap_explanations WHERE company_id = :c AND fiscal_period_id = :fp AND voucher_series = 'A'"),
        {"c": case.company, "fp": case.period},
      )
    ).all()
    assert len(rows) == 1
    assert (rows[0].gap_start, rows[0].gap_end) == (1, PARTIAL * 2)
    assert "partial.se" in rows[0].explanation

  async def test_refuses_an_import_that_is_not_undone(self, session: AsyncSession, case: Case) -> None:
    assert "SIE_REMOVAL_IMPORT_NOT_UNDONE" in await refusal(session, case, case.full, False)
    assert "SIE_REMOVAL_IMPORT_NOT_UNDONE" in await refusal(session, case, case.full)

  async def test_refuses_when_another_record_points_at_one_of_the_verifikat(self, session: AsyncSession, case: Case) -> None:
    # Even a reference that would cascade away with the verifikat refuses: a "no underlag needed" mark on a storno.
    storno = next(r for r in await ledger(session, case) if r["source_type"] == "storno")
    await session.execute(
      text("INSERT INTO journal_entry_no_doc_required (journal_entry_id, company_id, user_id, reason) VALUES (:je, :c, :u, 'Storno of an import')"),
      {"je": storno["id"], "c": case.company, "u": case.actor},
    )
    message = await refusal(session, case, case.partial, False)
    assert message.startswith("SIE_REMOVAL_ENTRIES_REFERENCED: ")
    assert "journal_entry_no_doc_required.journal_entry_id (1)" in message
    assert "SIE_REMOVAL_ENTRIES_REFERENCED" in await refusal(session, case, case.partial)
    assert len(await ledger(session, case)) == PARTIAL * 2 + FULL

  async def test_refuses_a_closed_year(self, session: AsyncSession, case: Case) -> None:
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :id"), {"id": case.period})
    assert "SIE_REMOVAL_PERIOD_CLOSED" in await refusal(session, case, case.partial, False)
    assert len(await ledger(session, case)) == PARTIAL * 2 + FULL

  async def test_a_refused_write_surfaces_the_databases_own_message(self, session: AsyncSession, case: Case) -> None:
    # Not in Accounted's file: a statement refused in the write phase reaches support with its own text (the RPC's
    # error), and nothing of the removal stays.
    await session.execute(
      text("""
        CREATE FUNCTION pg_temp.refuse_entry_delete() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'test refusal of the delete'; END $$
      """)
    )
    await session.execute(
      text("CREATE TRIGGER zz_test_refuse_delete BEFORE DELETE ON journal_entries FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_entry_delete()")
    )
    assert await refusal(session, case, case.partial, False) == "test refusal of the delete"
    assert len(await ledger(session, case)) == PARTIAL * 2 + FULL
    assert await scalar(session, "SELECT coalesce(current_setting('app.actor_label', true), '')") == ""

  async def test_refuses_without_a_reason_or_a_support_actor(self, session: AsyncSession, case: Case) -> None:
    with pytest.raises(SieRemovalError, match="SIE_REMOVAL_INVALID_INPUT") as short:
      await remove(session, case, case.partial, reason="short")
    assert (short.value.code, short.value.hint) == ("22023", "invalid_input")
    assert "SIE_REMOVAL_INVALID_INPUT" in await refusal(session, case, case.partial, actor=" ")


class TestTriggerBranches:
  """The three trigger functions revision 0013 changed: each bypass is bound to the import its setting names and to
  the one change it allows."""

  async def test_the_removal_setting_names_one_import(self, session: AsyncSession, case: Case) -> None:
    original = (await ledger(session, case))[0]
    async with refused(session, "SIE batch entries cannot be deleted"):
      async with sanctioned(session, "gnubok.allow_delete", support_sie_removal=case.full):
        await session.execute(text("DELETE FROM journal_entries WHERE id = :id"), {"id": original["id"]})

  async def test_the_removal_setting_does_not_delete_a_posted_verifikat_of_the_import(self, session: AsyncSession, case: Case) -> None:
    replacement = (await ledger(session, case))[-1]
    async with refused(session, "SIE batch entries cannot be deleted"):
      async with sanctioned(session, "gnubok.allow_delete", support_sie_removal=case.full):
        await session.execute(text("DELETE FROM journal_entries WHERE id = :id"), {"id": replacement["id"]})

  async def test_the_removal_setting_alone_does_not_delete(self, session: AsyncSession, case: Case) -> None:
    original = (await ledger(session, case))[0]
    async with refused(session, "Cannot delete journal entries"):
      async with sanctioned(session, support_sie_removal=case.partial):
        await session.execute(text("DELETE FROM journal_entries WHERE id = :id"), {"id": original["id"]})

  async def test_the_removal_setting_deletes_a_reversed_verifikat_of_the_import_it_names(self, session: AsyncSession, case: Case) -> None:
    rows = await ledger(session, case)
    original = rows[0]
    storno = next(r for r in rows if r["source_type"] == "storno" and r["voucher_number"] == PARTIAL + 1)
    async with sanctioned(session, "gnubok.allow_delete", support_sie_removal=case.partial):
      await session.execute(text("DELETE FROM journal_entries WHERE id = ANY (CAST(:ids AS uuid[]))"), {"ids": [str(original["id"]), str(storno["id"])]})
    assert await scalar(session, "SELECT count(*) FROM journal_entries WHERE id = :id", id=original["id"]) == 0

  async def test_the_renumber_setting_changes_only_the_voucher_number_in_a_locked_year(self, session: AsyncSession, case: Case) -> None:
    replacement = (await ledger(session, case))[-1]
    async with sanctioned(session, support_sie_renumber=case.full):
      await session.execute(text("UPDATE journal_entries SET voucher_number = 9000 WHERE id = :id"), {"id": replacement["id"]})
    assert await scalar(session, "SELECT voucher_number FROM journal_entries WHERE id = :id", id=replacement["id"]) == 9000

    async with refused(session, "Cannot modify a posted journal entry"):
      async with sanctioned(session, support_sie_renumber=case.full):
        await session.execute(text("UPDATE journal_entries SET voucher_number = 9001, description = 'Changed' WHERE id = :id"), {"id": replacement["id"]})

  async def test_the_renumber_setting_names_one_import(self, session: AsyncSession, case: Case) -> None:
    replacement = (await ledger(session, case))[-1]
    async with refused(session, "Cannot modify a posted journal entry"):
      async with sanctioned(session, support_sie_renumber=case.partial):
        await session.execute(text("UPDATE journal_entries SET voucher_number = 9000 WHERE id = :id"), {"id": replacement["id"]})

  async def test_the_period_lock_holds_without_the_renumber_setting(self, session: AsyncSession, case: Case) -> None:
    replacement = (await ledger(session, case))[-1]
    async with refused(session, "Cannot write to locked/closed fiscal period"):
      async with sanctioned(session, "gnubok.allow_metadata_rattelse"):
        await session.execute(text("UPDATE journal_entries SET description = 'Changed' WHERE id = :id"), {"id": replacement["id"]})

  async def test_the_renumber_setting_does_not_open_a_closed_year(self, session: AsyncSession, case: Case) -> None:
    replacement = (await ledger(session, case))[-1]
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :id"), {"id": case.period})
    async with refused(session, "Cannot write to locked/closed fiscal period"):
      async with sanctioned(session, support_sie_renumber=case.full):
        await session.execute(text("UPDATE journal_entries SET voucher_number = 9000 WHERE id = :id"), {"id": replacement["id"]})
