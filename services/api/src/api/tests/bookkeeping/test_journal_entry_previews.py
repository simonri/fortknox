"""The dry-run previews of journal-entry-corrections.ts and journal-entry-edits.ts (bookkeeping.api.09):
previewMetadataCorrection, previewLineRattelse, previewRedate and previewDraftUpdate, against real Postgres.

Accounted has no test file of its own for these (the v1 operations and MCP tools that pass dryRun are tested in their
own modules), so these pin the refusal sentences and one happy path each. The redate and draft-update previews call
public_api's checkPeriodLock and ledger's findUnresolvableAccounts, still PortStubs: those cases are needs_stub.
"""

from datetime import date
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import structlog
import structlog.testing
from api.bookkeeping import engine, journal_entry_corrections
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.journal_entry_corrections import correct_journal_entry_metadata, redate_journal_entry, strike_journal_entry_lines
from api.bookkeeping.journal_entry_edits import update_draft_journal_entry
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.service import BookkeepingDatabaseError
from api.reports import vat_revenue_accounts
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

    other = await insert_posted_journal_entry(session, s, voucher_number=3)
    outcome = await correct_journal_entry_metadata(_ctx(session, s), str(other), {"entry_date": "2027-02-01"}, dry_run=True)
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


async def _stornoed(session: AsyncSession) -> tuple[Seeded, UUID, str]:
  """A posted verifikat whose storno stands in the same company: it stays 'posted' in its own year."""
  s = await seed_company(session)
  original = await insert_posted_journal_entry(session, s, voucher_number=1)
  storno = await insert_posted_journal_entry(
    session, s, voucher_number=2, source_type="storno", reverses_id=original, lines=(Line("3001", debit_amount=1000), Line("1930", credit_amount=1000))
  )
  return s, original, str(storno)


class TestAVerifikatStornoedInALaterPeriod:
  """Extra: the refusal both tracks answer once a storno stands, on the preview and the commit alike."""

  @pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "commit"])
  @pytest.mark.parametrize("door", ["metadata", "lines"])
  async def test_refuses_the_inline_rattelse_naming_the_storno(self, session: AsyncSession, door: str, dry_run: bool) -> None:
    s, original, storno = await _stornoed(session)
    if door == "metadata":
      outcome = await correct_journal_entry_metadata(_ctx(session, s), str(original), {"description": "Ny text"}, dry_run=dry_run)
    else:
      input_ = {"strike_line_ids": [(await _line_ids(session, original))[1]], "lines": [{"account_number": "3041", "debit_amount": 0, "credit_amount": 1000}]}
      outcome = await strike_journal_entry_lines(_ctx(session, s), str(original), input_, dry_run=dry_run)
    assert (outcome.code, outcome.details) == ("JOURNAL_RATTELSE_REFUSED", {"rule": "stornoed_in_later_period", "storno_id": storno})
    assert outcome.message_sv == "Verifikationen är redan rättad med storno i en senare period. Rätta det rättade verifikatet i stället."
    assert await _voucher_unchanged(session, original) == ("Test entry", "2026-06-01")

  async def test_refuses_the_redate_preview(self, session: AsyncSession) -> None:
    s, original, storno = await _stornoed(session)
    outcome = await redate_journal_entry(_ctx(session, s), str(original), {"new_entry_date": "2026-07-01"}, dry_run=True)
    assert (outcome.code, outcome.details) == ("JOURNAL_RATTELSE_REFUSED", {"rule": "stornoed_in_later_period", "storno_id": storno})

  @pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "commit"])
  async def test_fails_closed_when_the_stornos_cannot_be_read(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, dry_run: bool) -> None:
    s = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)

    async def unreadable(*_args: Any) -> None:
      raise BookkeepingDatabaseError("load_stornos_of_original", "timeout")

    monkeypatch.setattr(journal_entry_corrections, "standing_storno_of", unreadable)
    outcome = await correct_journal_entry_metadata(_ctx(session, s), str(entry_id), {"description": "Ny text"}, dry_run=dry_run)
    assert outcome.code == "JOURNAL_RATTELSE_FAILED"
    assert await _voucher_unchanged(session, entry_id) == ("Test entry", "2026-06-01")


class TestABookedSalaryRunsVerifikat:
  """Extra: the previews refuse what the RPCs refuse at commit (migrations 20261128150000 and 20261128170000)."""

  async def _salary(self, session: AsyncSession) -> tuple[Seeded, str, str]:
    s, run = await seed_company(session), uuid4()
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1, source_type="salary_payment", source_id=run)
    await session.execute(
      text("""
        INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status, salary_entry_id)
        VALUES (:id, :c, :u, 2026, 6, DATE '2026-06-01', 'booked', :e)
      """),
      {"id": run, "c": s.company_id, "u": s.user_id, "e": entry_id},
    )
    return s, str(entry_id), str(run)

  async def test_refuses_its_lines_and_a_new_date_but_not_its_text(self, session: AsyncSession) -> None:
    s, entry_id, run = await self._salary(session)
    ctx = _ctx(session, s)
    lines = await strike_journal_entry_lines(ctx, entry_id, {"strike_line_ids": [], "lines": []}, dry_run=True)
    moved = await correct_journal_entry_metadata(ctx, entry_id, {"entry_date": "2026-06-02"}, dry_run=True)
    for outcome in (lines, moved):
      assert outcome.code == "SALARY_RUN_CORRECTION_OWN_FLOW"
      assert cast(Any, outcome.error).salaryRunId == run
    assert (await correct_journal_entry_metadata(ctx, entry_id, {"description": "Ny text"}, dry_run=True)).ok

  async def test_fails_closed_when_the_run_cannot_be_read(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, entry_id, _ = await self._salary(session)

    async def unreadable(*_args: Any) -> None:
      raise BookkeepingDatabaseError("load_correction_register", "timeout")

    monkeypatch.setattr(journal_entry_corrections, "assert_no_own_correction_flow", unreadable)
    outcome = await correct_journal_entry_metadata(_ctx(session, s), entry_id, {"entry_date": "2026-06-02"}, dry_run=True)
    assert outcome.code == "JOURNAL_RATTELSE_FAILED"

  async def test_answers_the_rpcs_own_refusal_as_the_same_error(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, entry_id, run = await self._salary(session)

    async def refuse(*_args: Any) -> None:
      raise RpcError("Verifikationen hör till en bokförd lönekörning.", hint="salary_run_correction_own_flow", details=run)

    monkeypatch.setattr(engine, "correct_entry_metadata", refuse)
    outcome = await correct_journal_entry_metadata(_ctx(session, s), entry_id, {"entry_date": "2026-06-02"})
    assert (outcome.code, cast(Any, outcome.error).salaryRunId) == ("SALARY_RUN_CORRECTION_OWN_FLOW", run)


class TestImportmomsWithoutItsBase:
  """Extra (#94): judged on the kept plus the added lines, never the added lines alone."""

  @pytest.fixture(autouse=True)
  def _chart_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def bas_only(_session: AsyncSession, _company_id: Any) -> dict[str, Any]:
      return {"mappingByAccount": {}, "explicitAccounts": set()}

    monkeypatch.setattr(vat_revenue_accounts, "fetch_dynamic_vat_accounts", bas_only)

  async def _import(self, session: AsyncSession) -> tuple[Seeded, UUID, list[str]]:
    s = await seed_company(session)
    await _chart(session, s, "1930", "2614", "2615", "2645", "4515", "4545", "5410")
    lines = (Line("4545", debit_amount=1000), Line("2645", debit_amount=250), Line("2615", credit_amount=250), Line("1930", credit_amount=1000))
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1, lines=lines)
    return s, entry_id, await _line_ids(session, entry_id)

  @pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "commit"])
  async def test_refuses_a_rattelse_that_takes_the_base_out(self, session: AsyncSession, dry_run: bool) -> None:
    s, entry_id, ids = await self._import(session)
    cost = [{"account_number": "4515", "debit_amount": 1000, "credit_amount": 0}]
    outcome = await strike_journal_entry_lines(_ctx(session, s), str(entry_id), {"strike_line_ids": [ids[0]], "lines": cost}, dry_run=dry_run)
    assert (outcome.code, outcome.details) == ("IMPORT_VAT_WITHOUT_BASE", {"import_vat_accounts": ["2615"]})
    assert (outcome.message_sv or "").startswith("Efter rättelsen skulle verifikationen ha importmoms på 2615")
    assert await _line_ids(session, entry_id) == ids

  @pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "commit"])
  async def test_passes_a_rattelse_whose_base_is_a_kept_line_or_whose_importmoms_goes(self, session: AsyncSession, dry_run: bool) -> None:
    s, entry_id, ids = await self._import(session)
    moved = [{"account_number": "2614", "debit_amount": 0, "credit_amount": 250}, {"account_number": "4515", "debit_amount": 1000, "credit_amount": 0}]
    outcome = await strike_journal_entry_lines(_ctx(session, s), str(entry_id), {"strike_line_ids": [ids[2], ids[0]], "lines": moved}, dry_run=dry_run)
    assert outcome.ok, outcome
    kept = await insert_posted_journal_entry(
      session,
      s,
      voucher_number=2,
      lines=(
        Line("4545", debit_amount=1000),
        Line("2645", debit_amount=250),
        Line("5410", debit_amount=100),
        Line("2615", credit_amount=250),
        Line("1930", credit_amount=1100),
      ),
    )
    other_cost = [{"account_number": "4515", "debit_amount": 100, "credit_amount": 0}]
    input_ = {"strike_line_ids": [(await _line_ids(session, kept))[2]], "lines": other_cost}
    assert (await strike_journal_entry_lines(_ctx(session, s), str(kept), input_, dry_run=dry_run)).ok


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
