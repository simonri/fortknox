"""The dry-run previews of journal-entry-corrections.ts and journal-entry-edits.ts (bookkeeping.api.09):
previewMetadataCorrection, previewLineRattelse, previewRedate and previewDraftUpdate, against real Postgres.

Accounted has no test file of its own for these (the v1 operations and MCP tools that pass dryRun are tested in their
own modules), so these pin the refusal sentences and one happy path each. The redate and draft-update previews call
public_api's checkPeriodLock and ledger's findUnresolvableAccounts, still PortStubs: those cases are needs_stub.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import structlog
import structlog.testing
from api.bookkeeping import journal_entry_corrections
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.journal_entry_corrections import correct_journal_entry_metadata, redate_journal_entry, strike_journal_entry_lines
from api.bookkeeping.journal_entry_edits import update_draft_journal_entry
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def _ctx(session: AsyncSession, s: Seeded) -> OperationContext:
  return OperationContext(session=session, company_id=s.company_id, user_id=s.user_id, log=structlog.get_logger("test"))


async def _chart(session: AsyncSession, s: Seeded, *accounts: str) -> None:
  for account in accounts:
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
        VALUES (:u, :c, :a, :a, CAST(left(:a, 1) AS int), 'asset', 'debit') ON CONFLICT DO NOTHING
      """),
      {"u": s.user_id, "c": s.company_id, "a": account},
    )


async def _line_ids(session: AsyncSession, entry_id: UUID) -> list[str]:
  rows = await session.execute(text("SELECT id FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY sort_order"), {"id": entry_id})
  return [str(r[0]) for r in rows]


async def _voucher_unchanged(session: AsyncSession, entry_id: UUID) -> tuple[str, str]:
  row = (await session.execute(text("SELECT description, CAST(entry_date AS text) FROM journal_entries WHERE id = :id"), {"id": entry_id})).one()
  return row[0], row[1]


class TestPreviewMetadataCorrection:
  async def test_answers_the_old_and_new_values_and_writes_nothing(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=4)
    outcome = await correct_journal_entry_metadata(_ctx(session, s), str(entry_id), {"description": "  Ny text  ", "entry_date": "2026-06-15"}, dry_run=True)
    assert outcome.ok and outcome.dry_run
    preview: dict[str, Any] = outcome.preview
    assert preview["voucher"] == "A4"
    assert preview["changed"] is True
    assert (preview["old_description"], preview["new_description"]) == ("Test entry", "Ny text")
    assert (preview["old_entry_date"], preview["new_entry_date"]) == ("2026-06-01", "2026-06-15")
    assert preview["will"].startswith("correct the text/date inside the same verifikat")
    assert await _voucher_unchanged(session, entry_id) == ("Test entry", "2026-06-01")

  async def test_says_nothing_changes_for_equal_values(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
    outcome = await correct_journal_entry_metadata(_ctx(session, s), str(entry_id), {"description": "Test entry"}, dry_run=True)
    assert outcome.ok and outcome.preview["changed"] is False
    assert outcome.preview["will"] == "change nothing: the values equal the current ones"

  async def test_refuses_a_storno_a_draft_and_a_date_outside_the_period(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original = await insert_posted_journal_entry(session, s, voucher_number=1)
    storno = await insert_posted_journal_entry(
      session, s, voucher_number=2, source_type="storno", reverses_id=original, lines=(Line("3001", debit_amount=1000), Line("1930", credit_amount=1000))
    )
    outcome = await correct_journal_entry_metadata(_ctx(session, s), str(storno), {"description": "x"}, dry_run=True)
    assert (outcome.code, outcome.message_sv) == (
      "JOURNAL_RATTELSE_REFUSED",
      "Stornoverifikat kan inte rättas: rätta eller återför originalverifikatet i stället.",
    )

    draft = await insert_draft_journal_entry(session, s)
    outcome = await correct_journal_entry_metadata(_ctx(session, s), str(draft), {"description": "x"}, dry_run=True)
    assert (outcome.code, outcome.details) == ("CANNOT_CORRECT_NON_POSTED", {"current_status": "draft"})

    outcome = await correct_journal_entry_metadata(_ctx(session, s), str(original), {"entry_date": "2027-02-01"}, dry_run=True)
    assert outcome.code == "JOURNAL_RATTELSE_REFUSED"
    assert outcome.message_sv == (
      'Nytt datum måste ligga inom samma bokföringsperiod (2026-01-01 till 2026-12-31). Använd "Flytta till annat datum" för att byta period.'
    )
    assert outcome.details == {"period_start": "2026-01-01", "period_end": "2026-12-31", "use": "POST /journal-entries/{id}/redate"}

  async def test_refuses_behind_the_company_lock_date(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
    await session.execute(
      text(
        "INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, DATE '2026-06-30')"
        + " ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through"
      ),
      {"c": s.company_id, "u": s.user_id},
    )
    outcome = await correct_journal_entry_metadata(_ctx(session, s), str(entry_id), {"description": "x"}, dry_run=True)
    assert outcome.code == "JOURNAL_RATTELSE_PERIOD_LOCKED"
    assert outcome.message_sv == "Bokföringen är låst t.o.m. 2026-06-30: använd rättelseverifikat (storno)."
    assert outcome.details == {"reason": "company_lock_date_covers", "bookkeeping_locked_through": "2026-06-30"}

  async def test_answers_not_found_for_another_companys_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    other = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, other, voucher_number=1)
    outcome = await correct_journal_entry_metadata(_ctx(session, s), str(entry_id), {"description": "x"}, dry_run=True)
    assert outcome.code == "JOURNAL_ENTRY_NOT_FOUND"


class TestPreviewLineRattelse:
  async def test_answers_the_struck_added_and_resulting_lines(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _chart(session, s, "1930", "3001", "3041")
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=7)
    sale_line = (await _line_ids(session, entry_id))[1]
    outcome = await strike_journal_entry_lines(
      _ctx(session, s),
      str(entry_id),
      {"strike_line_ids": [sale_line], "lines": [{"account_number": "3041", "debit_amount": 0, "credit_amount": 1000, "line_description": "  Tjänst  "}]},
      dry_run=True,
    )
    assert outcome.ok and outcome.dry_run, outcome
    preview = outcome.preview
    assert preview["voucher"] == "A7"
    assert [line["account_number"] for line in preview["struck_lines"]] == ["3001"]
    assert preview["added_lines"] == [{"account_number": "3041", "debit_amount": 0.0, "credit_amount": 1000.0, "line_description": "Tjänst", "dimensions": {}}]
    assert [line["account_number"] for line in preview["resulting_lines"]] == ["1930", "3041"]
    assert (preview["total_debit"], preview["total_credit"], preview["changed_amount_sek"]) == (1000.0, 1000.0, 0.0)
    assert preview["would_seed_accounts"] == []
    assert preview["anchored_to"] == {"bank_transaction": False, "customer_payment": False, "supplier_payment": False}
    assert "bank_anchor_check" not in preview
    assert preview["will"].startswith("strike 1 line(s) and add 1 line(s) inside the same verifikat")
    assert len(await _line_ids(session, entry_id)) == 2

  async def test_refuses_unbalanced_identical_and_foreign_lines(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _chart(session, s, "1930", "3001")
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
    ids = await _line_ids(session, entry_id)
    ctx = _ctx(session, s)

    outcome = await strike_journal_entry_lines(
      ctx, str(entry_id), {"strike_line_ids": [ids[1]], "lines": [{"account_number": "3001", "debit_amount": 0, "credit_amount": 900}]}, dry_run=True
    )
    assert (outcome.code, outcome.details) == ("JOURNAL_ENTRY_NOT_BALANCED", {"total_debit": 1000.0, "total_credit": 900.0})

    outcome = await strike_journal_entry_lines(
      ctx, str(entry_id), {"strike_line_ids": [ids[1]], "lines": [{"account_number": "3001", "debit_amount": 0, "credit_amount": 1000}]}, dry_run=True
    )
    assert outcome.code == "MEANINGLESS_CORRECTION"

    outcome = await strike_journal_entry_lines(ctx, str(entry_id), {"strike_line_ids": ["00000000-0000-0000-0000-000000000001"], "lines": []}, dry_run=True)
    assert outcome.message_sv == "En eller flera rader som ska strykas hör inte till verifikationen."

    outcome = await strike_journal_entry_lines(
      ctx, str(entry_id), {"strike_line_ids": [ids[1]], "lines": [{"account_number": "3001", "debit_amount": 0, "credit_amount": 0}]}, dry_run=True
    )
    assert outcome.message_sv == "En rad måste ha ett belopp (konto 3001)."

    outcome = await strike_journal_entry_lines(ctx, str(entry_id), {"strike_line_ids": ids, "lines": []}, dry_run=True)
    assert outcome.message_sv == 'Verifikationen måste ha minst två rader efter rättelsen. Använd "Återför (storno)" för att makulera hela verifikationen.'


class TestPreviewRedate:
  async def test_refuses_an_unchanged_date_and_a_draft(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
    outcome = await redate_journal_entry(_ctx(session, s), str(entry_id), {"new_entry_date": "2026-06-01"}, dry_run=True)
    assert outcome.code == "MEANINGLESS_CORRECTION"
    draft = await insert_draft_journal_entry(session, s)
    outcome = await redate_journal_entry(_ctx(session, s), str(draft), {"new_entry_date": "2026-07-01"}, dry_run=True)
    assert outcome.code == "CANNOT_CORRECT_NON_POSTED"

  @pytest.mark.needs_stub("api.public_v1.service.check_period_lock")
  async def test_answers_the_storno_and_the_copy(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _chart(session, s, "1930", "3001")
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=3, entry_date=date(2026, 6, 1))
    outcome = await redate_journal_entry(_ctx(session, s), str(entry_id), {"new_entry_date": "2026-07-01"}, dry_run=True)
    assert outcome.ok and outcome.dry_run
    assert outcome.preview["storno"]["lines"][0]["credit_amount"] == 1000.0
    assert outcome.preview["corrected"]["description"] == "Rättelse: Test entry"

  async def test_refuses_as_not_found_when_the_line_read_fails(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # The TS read the lines in the entry's select, so a failed line read is the not-found refusal, never an empty preview.
    s = await seed_company(session)
    await _chart(session, s, "1930", "3001")
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=3, entry_date=date(2026, 6, 1))
    real_rows = journal_entry_corrections._rows

    async def failing_line_read(ctx: OperationContext, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
      if "FROM journal_entry_lines" in sql:
        raise DBAPIError("SELECT", {}, Exception("boom"))
      return await real_rows(ctx, sql, params)

    monkeypatch.setattr(journal_entry_corrections, "_rows", failing_line_read)
    with structlog.testing.capture_logs() as logs:
      outcome = await redate_journal_entry(_ctx(session, s), str(entry_id), {"new_entry_date": "2026-07-01"}, dry_run=True)
    assert not outcome.ok
    assert outcome.code == "JOURNAL_ENTRY_NOT_FOUND"
    assert any(log["event"] == "failed to load journal entry for redate preview" for log in logs)


class TestPreviewDraftUpdate:
  async def test_refuses_a_posted_entry_and_an_unbalanced_draft(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    posted = await insert_posted_journal_entry(session, s, voucher_number=1)
    lines = [{"account_number": "1930", "debit_amount": 100, "credit_amount": 0}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 90}]
    input_ = {"fiscal_period_id": str(s.fiscal_period_id), "entry_date": "2026-06-01", "description": "x", "lines": lines}
    outcome = await update_draft_journal_entry(_ctx(session, s), str(posted), input_, dry_run=True)
    assert outcome.code == "CANNOT_EDIT_NON_DRAFT"
    draft = await insert_draft_journal_entry(session, s)
    outcome = await update_draft_journal_entry(_ctx(session, s), str(draft), input_, dry_run=True)
    assert outcome.code == "JOURNAL_ENTRY_NOT_BALANCED"

  @pytest.mark.needs_stub("api.public_v1.service.check_period_lock")
  async def test_answers_the_replaced_header_and_lines(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    draft = await insert_draft_journal_entry(session, s)
    lines = [{"account_number": "1930", "debit_amount": 100, "credit_amount": 0}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 100}]
    input_ = {"fiscal_period_id": str(s.fiscal_period_id), "entry_date": "2026-06-01", "description": "x", "lines": lines}
    outcome = await update_draft_journal_entry(_ctx(session, s), str(draft), input_, dry_run=True)
    assert outcome.ok and outcome.preview["voucher_series"] == "A"
