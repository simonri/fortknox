"""Adding a file's new verifikat to an imported year (issue #108; port of src/lib/import/__tests__/sie-append.test.ts, 25
cases). Where the TS scripted the books' verdicts, the year is imported here by the job itself and sie_append_plan reads it."""

from datetime import date
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.accounts.bas_data.result_accounts import is_year_end_account
from api.bookkeeping.journal_rpc import RpcError
from api.companies.scoping import company_scope
from api.settings import settings
from api.sie import append, import_learning, job_worker, service
from api.sie.append import (
  SIEAppendPlan,
  append_conflict_refusal,
  append_voucher_imbalance,
  invalid_skipped_vouchers,
  plan_sie_append,
  select_sie_append_entries,
)
from api.sie.job_submission import append_job_options
from api.sie.parser import parse_sie_file
from api.sie.voucher_preparation import prepare_sie_vouchers
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry, insert_user, seed_company
from api.tests.import_export.arcim import insert_sie_import
from api.tests.import_export.sie_files import identity, mapping
from api.vat import filing_record_store
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ACCOUNTS = ("1930", "3001", "6110", "2890", "8999", "2099", "3740")
MAPPINGS = [mapping(number, number) for number in ACCOUNTS]
OPTIONS = {"filename": "bas.se", "createFiscalPeriod": False, "importOpeningBalances": True, "importTransactions": True}


def ver(series: str, number: str, day: str, description: str, *lines: tuple[str, str]) -> str:
  return "\n".join([f'#VER {series} {number} {day} "{description}"', "{", *(f"#TRANS {account} {{}} {amount}" for account, amount in lines), "}"])


def sie(*records: str, program: str = "Fortnox") -> str:
  chart = [f'#KONTO {number} "Konto {number}"' for number in ACCOUNTS]
  return "\n".join(["#FLAGGA 0", f'#PROGRAM "{program}" "3.0"', "#SIETYP 4", "#RAR 0 20260101 20261231", *chart, *records])


def ib(amount: str) -> str:
  return f"#IB 0 1930 {amount}\n#IB 0 2099 -{amount}"


A1 = ver("A", "1", "20260304", "Faktura 1", ("1930", "100.00"), ("3001", "-100.00"))
A2 = ver("A", "2", "20260305", "Faktura 2", ("1930", "200.00"), ("3001", "-200.00"))
CARD = ver('""', '""', "20260306", "Kortköp", ("6110", "50.00"), ("2890", "-50.00"))
K1 = ver("K", "1", "20260307", "Kort", ("6110", "30.00"), ("2890", "-30.00"))


class Books:
  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session, self.s = session, seeded

  async def imported(self, *records: str, program: str = "Fortnox") -> str:
    """The year's import, run to its end by the worker."""
    job = await service.submit_sie_job(self.session, self.s.company_id, self.s.user_id, sie(*records, program=program), MAPPINGS, OPTIONS)
    await job_worker.run_sie_worker(self.session, import_id=str(job["id"]), budget_ms=60_000)
    state = await self.session.execute(text("SELECT job_state, error_message FROM sie_imports WHERE id = :i"), {"i": job["id"]})
    assert tuple(state.one()) == ("completed", None)
    return str(job["id"])

  async def plan(self, *records: str, mappings: list[dict[str, Any]] = MAPPINGS, **options: Any) -> SIEAppendPlan:
    return await plan_sie_append(self.session, self.s.company_id, parse_sie_file(sie(*records)), mappings, options)

  async def refused(self, *records: str, **options: Any) -> tuple[str, str]:
    refusal = (await self.plan(*records, **options)).refusal
    assert refusal is not None
    return refusal.code, refusal.message

  async def set_year(self, assignment: str) -> None:
    await self.session.execute(text(f"UPDATE fiscal_periods SET {assignment} WHERE id = :p"), {"p": self.s.fiscal_period_id})


@pytest_asyncio.fixture
async def books(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Books:
  monkeypatch.setattr(settings, "SIE_IMPORT_JOBS", "true")
  monkeypatch.setattr(service, "sweep_bank_rows_after_sie_import", AsyncMock(return_value=None))
  monkeypatch.setattr(import_learning, "learn_from_completed_sie_import", AsyncMock(return_value={"templates": 0, "parties": None}))
  return Books(session, await seed_company(session))


@pytest.fixture
def unasked(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  asked = AsyncMock(side_effect=AssertionError("the books are asked for verdicts"))
  monkeypatch.setattr(append, "sie_append_plan", asked)
  return asked


def seen(plan: SIEAppendPlan, *keys: str) -> list[tuple[Any, ...]]:
  return [tuple(voucher[key] for key in keys) for voucher in plan.vouchers]


@pytest.mark.asyncio
class TestPlan:
  async def test_adds_only_what_the_books_do_not_hold(self, books: Books) -> None:
    base = await books.imported(A1)
    plan = await books.plan(A1, A2)
    assert plan.refusal is None
    assert (plan.fiscal_period_id, plan.base_import_id) == (str(books.s.fiscal_period_id), base)
    assert plan.fiscal_year == {"start": "2026-01-01", "end": "2026-12-31"}
    assert plan.counts == {"total": 2, "present": 1, "conflicts": 0, "possibleDuplicates": 0, "new": 1, "toAdd": 1}
    assert seen(plan, "sourceId", "verdict", "amount", "matchedVoucher") == [("A2", "new", 200, None)]

  async def test_reads_source_numbers_within_the_files_program(self, books: Books) -> None:
    await books.imported(A1, program="Visma")
    # The same number from another program says nothing; the day and the lines still do.
    assert seen(await books.plan(A1, A2), "sourceId", "verdict", "matchedVoucher") == [("A1", "possible_duplicate", "A1"), ("A2", "new", None)]

  async def test_a_voucher_after_a_cancelled_one_is_asked_with_its_hold_and_added_without_it(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    """crm#1599."""
    await books.imported(A1)
    asked = AsyncMock(side_effect=append.sie_append_plan)
    monkeypatch.setattr(append, "sie_append_plan", asked)
    cancelled = '#VER A 2 20260305 "Makulerad"\n{\n#BTRANS 1930 {} 200.00\n#BTRANS 3001 {} -200.00\n}'
    plan = await books.plan(A1, cancelled, ver("A", "3", "20260306", "Faktura 3", ("1930", "300.00"), ("3001", "-300.00")))
    assert plan.refusal is None
    sent = asked.await_args_list[0].args[4]
    assert [(entry["sourceId"], entry.get("numberGap", {}).get("count", 0)) for entry in sent] == [("A1", 0), ("A3", 1)]
    assert (plan.counts["new"], plan.counts["toAdd"]) == (1, 1)

  async def test_a_possible_duplicate_is_skipped_until_the_user_includes_it(self, books: Books) -> None:
    await books.imported(A1)
    lines = (Line("6110", debit_amount=50), Line("2890", credit_amount=50))
    await insert_posted_journal_entry(books.session, books.s, voucher_number=7, voucher_series="M", entry_date=date(2026, 3, 6), lines=lines)
    code, message = await books.refused(A1, CARD)
    assert code == "SIE_IMPORT_APPEND_NOTHING_NEW"
    assert "1 är redan bokförda och 1 ser ut som dubbletter" in message
    included = await books.plan(A1, CARD, includePossibleDuplicates=True)
    assert included.refusal is None
    assert (included.counts["possibleDuplicates"], included.counts["toAdd"]) == (1, 1)
    assert seen(included, "sourceId", "matchedVoucher") == [("#2", "M7")]

  async def test_a_booked_voucher_that_changed_refuses_the_whole_append(self, books: Books) -> None:
    await books.imported(ver("A", "1", "20260304", "Faktura 1", ("1930", "90.00"), ("3001", "-90.00")))
    refusal = (await books.plan(A1, A2)).refusal
    assert refusal is not None
    assert refusal.code == "SIE_IMPORT_APPEND_CONFLICT"
    assert "annat innehåll: A1. " in refusal.message
    assert refusal.details == {"conflicts": [{"sourceId": "A1", "voucher": "A1"}]}

  async def test_an_ib_other_than_the_years_refuses(self, books: Books) -> None:
    await books.imported(ib("400.00"), A1)
    assert (await books.plan(ib("400.00"), A2)).refusal is None
    code, message = await books.refused(ib("500.00"), A2)
    assert code == "SIE_IMPORT_APPEND_OPENING_BALANCE_DIFFERS"
    assert "på 2 konton: 1930 (filen 500, bokfört 400), 2099 (filen -500, bokfört -400). " in message

  async def test_balance_is_strict_where_the_import_books_an_oresutjamning(self, books: Books) -> None:
    await books.imported(A1)
    code, message = await books.refused(ver("A", "3", "20260308", "Avrundad", ("1930", "100.50"), ("3001", "-100.00")))
    assert code == "SIE_IMPORT_APPEND_INVALID_VOUCHERS"
    assert message.startswith("1 nya verifikationer balanserar inte på öret: A3. En påfyllnad")

  async def test_an_unmapped_account_in_a_new_voucher_refuses(self, books: Books) -> None:
    await books.imported(A1)
    code, message = await books.refused(A2, mappings=[row for row in MAPPINGS if row["sourceAccount"] != "3001"])
    assert code == "SIE_IMPORT_APPEND_INVALID_VOUCHERS"
    assert "konton utan mappning: A2" in message

  async def test_a_locked_year_refuses_with_the_imports_own_sentence(self, books: Books, unasked: AsyncMock) -> None:
    await books.imported(A1)
    await books.set_year("locked_at = now()")
    code, message = await books.refused(A2)
    assert code == "SIE_IMPORT_PERIOD_LOCKED"
    assert "är låst" in message
    unasked.assert_not_awaited()

  async def test_a_new_voucher_behind_the_companys_lock_date_refuses(self, books: Books) -> None:
    await books.imported(A1)
    await books.session.execute(
      text("""INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, '2026-03-31')
              ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through"""),
      {"c": books.s.company_id, "u": books.s.user_id},
    )
    code, message = await books.refused(A2)
    assert code == "SIE_IMPORT_PERIOD_LOCKED"
    assert "låst t.o.m. 2026-03-31, och filens första nya verifikation är daterad 2026-03-05" in message

  async def test_a_year_without_an_import_to_add_to_refuses(self, books: Books, unasked: AsyncMock) -> None:
    code, message = await books.refused(A2)
    assert code == "SIE_IMPORT_APPEND_NO_BASE"
    assert "Importera filen som en vanlig import" in message
    await books.session.execute(text("DELETE FROM fiscal_periods WHERE id = :p"), {"p": books.s.fiscal_period_id})
    code, message = await books.refused(A2)
    assert code == "SIE_IMPORT_APPEND_NO_BASE"
    assert message.startswith("Det finns inget räkenskapsår för 2026-01-01 till 2026-12-31")
    unasked.assert_not_awaited()

  async def test_names_the_way_out_when_the_import_is_from_before_import_jobs(self, books: Books, unasked: AsyncMock) -> None:
    """crm#1816. Still a refusal: a legacy import is never an append base."""
    year = {"fiscal_year_start": date(2026, 1, 1), "fiscal_year_end": date(2026, 12, 31), "fiscal_period_id": books.s.fiscal_period_id}
    await insert_sie_import(books.session, books.s.company_id, books.s.user_id, **year)
    plan = await books.plan(A2)
    assert plan.base_import_id is None
    assert plan.refusal is not None
    assert plan.refusal.code == "SIE_IMPORT_APPEND_NO_BASE"
    assert plan.refusal.details == {"fiscal_period_id": str(books.s.fiscal_period_id), "reason": "legacy_import"}
    assert "Bokföring > Ny verifikation" in plan.refusal.message
    assert "vanlig import" not in plan.refusal.message
    unasked.assert_not_awaited()

  async def test_maps_a_series_the_year_lacks_and_lists_the_years_own(self, books: Books) -> None:
    await books.imported(A1, ver("B", "1", "20260304", "Betalning", ("1930", "10.00"), ("3001", "-10.00")))
    plan = await books.plan(A2, K1, seriesMap={"K": "A"})
    assert plan.series == [
      {"source": "A", "target": "A", "exists": True, "vouchers": 1},
      {"source": "K", "target": "A", "exists": False, "vouchers": 1},
    ]
    assert plan.year_series == ["A", "B"]
    assert seen(plan, "sourceId", "series") == [("A2", "A"), ("K1", "A")]

  async def test_warns_about_a_filed_vat_period_and_about_year_end_vouchers(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await books.imported(A1)
    filing = {"tax_period": "2026-03", "period_start": "2026-03-01", "period_end": "2026-03-31", "filed_on": "2026-05-12"}
    monkeypatch.setattr(filing_record_store, "list_vat_filings", AsyncMock(return_value=[filing]))
    following = await insert_fiscal_period(
      books.session, books.s.user_id, books.s.company_id, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027"
    )
    year = Seeded(books.s.user_id, books.s.company_id, following)
    lines = (Line("1930", debit_amount=100), Line("2099", credit_amount=100))
    entry_id = await insert_posted_journal_entry(books.session, year, voucher_number=1, entry_date=date(2027, 1, 1), source_type="opening_balance", lines=lines)
    await books.session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": entry_id, "p": following})
    plan = await books.plan(A2, ver("A", "9", "20261231", "Årets resultat", ("8999", "100.00"), ("2099", "-100.00")))
    assert plan.refusal is None
    assert seen(plan, "sourceId", "yearEnd") == [("A2", False), ("A9", True)]
    vat, year_end = plan.warnings
    assert vat.startswith("Momsdeklarationen för 2026-03 är redan inlämnad, och 1 av de nya verifikationerna hamnar")
    assert year_end.startswith("1 av de nya verifikationerna är bokslutsverifikationer (A9). Räkenskapsåret 2027 har redan en bokförd ingående balans")

  async def test_the_job_books_what_the_plan_showed(self, books: Books) -> None:
    base = await books.imported(A1)
    content = sie(A1, A2, K1)
    options = {**OPTIONS, "onExistingPeriod": "append", "seriesMap": {"K": "A"}}
    job = await service.submit_sie_job(books.session, books.s.company_id, books.s.user_id, content, MAPPINGS, options)
    await job_worker.run_sie_worker(books.session, import_id=str(job["id"]), budget_ms=60_000)
    finished = await books.session.execute(text("SELECT job_state, base_import_id, job_result FROM sie_imports WHERE id = :i"), {"i": job["id"]})
    state, base_id, result = finished.one()
    assert (state, str(base_id)) == ("completed", base)
    assert result["details"]["append"] == {"baseImportId": base, "added": 2, "present": 1, "possibleDuplicatesSkipped": 0, "possibleDuplicatesIncluded": 0}
    booked = await books.session.execute(
      text(
        "SELECT voucher_series || voucher_number, source_voucher_series || source_voucher_number FROM journal_entries WHERE import_batch_id = :i ORDER BY 1"
      ),
      {"i": job["id"]},
    )
    assert [tuple(row) for row in booked] == [("A2", "A2"), ("A3", "K1")]
    # Asked again, the books hold every voucher, the one moved to another series too.
    assert (await books.refused(A1, A2, K1))[1] == "Filen innehåller inga nya verifikationer: alla 3 är redan bokförda."

  async def test_the_books_are_asked_in_bounded_requests(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await books.imported(A1)
    monkeypatch.setattr(append, "_PLAN_REQUEST_ENTRIES", 2)
    asked = AsyncMock(side_effect=append.sie_append_plan)
    monkeypatch.setattr(append, "sie_append_plan", asked)
    assert (await books.plan(A1, A2, CARD, K1, K1.replace("K 1", "K 2"))).counts["new"] == 4
    assert [len(call.args[4]) for call in asked.await_args_list] == [2, 2, 1]

  async def test_an_unknown_year_and_a_non_member_are_refused(self, books: Books) -> None:
    with pytest.raises(RpcError, match="Fiscal period not found"):
      await append.sie_append_plan(books.session, books.s.company_id, uuid4(), None, [])
    stranger: UUID = await insert_user(books.session)
    async with company_scope(books.session, stranger, books.s.company_id):
      with pytest.raises(RpcError, match="not a member of company"):
        await append.sie_append_plan(books.session, books.s.company_id, books.s.fiscal_period_id, None, [])


BALANCED = {"lines": [{"account": "1930", "amount": 10}, {"account": "3001", "amount": -10}]}
ACCOUNT_MAP = identity("1930", "3001")


def entry(ordinal: int, source_id: str, series: str = "A", **more: Any) -> dict[str, Any]:
  return {"sourceOrdinal": ordinal, "sourceId": source_id, "series": series, "lines": [], **more}


def verdicts(*given: str, start: int = 0) -> dict[int, dict[str, Any]]:
  return {
    ordinal: {"sourceOrdinal": ordinal, "verdict": verdict, "entryId": None, "voucher": None if verdict == "new" else f"A{ordinal}"}
    for ordinal, verdict in enumerate(given, start)
  }


class TestSelect:
  def test_applies_each_verdict_and_the_series_map(self) -> None:
    entries = [entry(0, "A1"), entry(1, "A2"), entry(2, "B#3"), entry(3, "K4", "K")]
    given = verdicts("present", "conflict", "possible_duplicate", "new")
    result = select_sie_append_entries(entries, given, lambda _ordinal: BALANCED, ACCOUNT_MAP, {"seriesMap": {"K": "A"}})
    assert (result.present, result.possible_duplicates_skipped) == (1, 1)
    assert result.conflicts == [{"sourceId": "A2", "voucher": "A1"}]
    assert [(chosen["sourceId"], chosen["series"]) for chosen in result.entries] == [("K4", "A")]

  def test_an_appended_voucher_holds_no_numbers(self) -> None:
    held = entry(51, "A51", numberGap={"count": 1, "explanation": "SIE-import: A50 bokfördes inte."})
    result = select_sie_append_entries([held], verdicts("new", start=51), lambda _ordinal: BALANCED, ACCOUNT_MAP, {})
    assert result.entries == [entry(51, "A51")]

  def test_raises_when_the_books_gave_no_verdict(self) -> None:
    with pytest.raises(RuntimeError, match="no verdict"):
      select_sie_append_entries([entry(0, "A1")], {}, lambda _ordinal: BALANCED, ACCOUNT_MAP, {})


BASE_OPTIONS = {"filename": "append.se", "createFiscalPeriod": True, "importOpeningBalances": True, "importTransactions": True}


class TestSeries:
  """crm#1751: the file's own series are kept, voucherSeries (B without one) fills a missing one, and the series map moves a
  series after that. The file has the series A and K, and a card voucher without one ("#2")."""

  @pytest.mark.asyncio
  async def test_a_voucher_without_a_series_is_booked_in_the_chosen_one(self, books: Books) -> None:
    await books.imported(A1)
    plan = await books.plan(A2, CARD, K1, voucherSeries="N")
    assert plan.refusal is None
    assert seen(plan, "sourceId", "series") == [("A2", "A"), ("#2", "N"), ("K1", "K")]
    assert [(series["source"], series["target"]) for series in plan.series] == [("A", "A"), ("K", "K"), ("N", "N")]

  @pytest.mark.asyncio
  async def test_and_in_b_when_none_is_chosen(self, books: Books) -> None:
    await books.imported(A1)
    assert seen(await books.plan(A2, CARD, K1), "sourceId", "series") == [("A2", "A"), ("#2", "B"), ("K1", "K")]

  @pytest.mark.asyncio
  async def test_a_series_the_map_leaves_out_keeps_its_letter(self, books: Books) -> None:
    await books.imported(A1, ver("N", "1", "20260304", "Betalning", ("1930", "10.00"), ("3001", "-10.00")))
    plan = await books.plan(A2, CARD, K1, voucherSeries="N", seriesMap={"K": "A"})
    assert seen(plan, "sourceId", "series") == [("A2", "A"), ("#2", "N"), ("K1", "A")]
    assert {"source": "N", "target": "N", "exists": True, "vouchers": 1} in plan.series

  def test_the_job_seals_the_chosen_series_and_books_what_the_plan_showed(self) -> None:
    parsed = parse_sie_file(sie(A2, CARD, K1))
    given = {**BASE_OPTIONS, "voucherSeries": "N", "seriesMap": {"K": "A"}, "openingBalanceSeries": "Z", "supersedesImportId": str(UUID(int=1))}
    sealed = append_job_options(given, parsed)
    assert sealed == {
      "filename": "append.se",
      "voucherSeries": "N",
      "seriesMap": {"K": "A"},
      "onExistingPeriod": "append",
      "createFiscalPeriod": False,
      "importOpeningBalances": False,
      "importTransactions": True,
      "updateAccountNames": False,
    }
    account_map = identity(*ACCOUNTS)
    prepared = prepare_sie_vouchers(parsed, account_map, sealed["voucherSeries"], "job-1", start_ordinal=0, account_ids={n: f"acc-{n}" for n in ACCOUNTS})
    entries = prepared["preparedEntries"]
    selected = select_sie_append_entries(entries, verdicts("new", "new", "new"), lambda ordinal: parsed["vouchers"][ordinal], account_map, sealed)
    assert [(chosen["sourceId"], chosen["series"]) for chosen in selected.entries] == [("A2", "A"), ("#2", "N"), ("K1", "A")]

  def test_no_series_is_sealed_where_it_changes_nothing(self) -> None:
    without, every = parse_sie_file(sie(A2, CARD, K1)), parse_sie_file(sie(A2, K1))
    assert "voucherSeries" not in append_job_options({**BASE_OPTIONS, "voucherSeries": "B"}, without)
    assert "voucherSeries" not in append_job_options({**BASE_OPTIONS, "voucherSeries": "N"}, every)
    assert "voucherSeries" not in append_job_options(BASE_OPTIONS, without)


class TestHelpers:
  def test_a_vouchers_own_balance_in_ore_mapped_lines_only(self) -> None:
    def imbalance(*lines: tuple[str, float]) -> Decimal:
      return append_voucher_imbalance({"lines": [{"account": account, "amount": amount} for account, amount in lines]}, ACCOUNT_MAP)

    assert imbalance(("1930", 0.1), ("3001", 0.2), ("3001", -0.3)) == 0
    assert imbalance(("1930", 100.5), ("3001", -100), ("6110", 7)) == Decimal("0.5")

  def test_the_year_end_accounts(self) -> None:
    assert [is_year_end_account(account, "2099") for account in ("8811", "8999", "2099", "1930", "2098")] == [True, True, True, False, False]

  def test_a_skipped_voucher_is_kept_unless_it_is_empty(self) -> None:
    skipped = [{"voucherId": "A1", "reason": "unmapped"}, {"voucherId": "A2", "reason": "single_line"}, {"voucherId": "A3", "reason": "zero_lines"}]
    assert invalid_skipped_vouchers(skipped) == [{"sourceId": "A1", "reason": "unmapped"}, {"sourceId": "A2", "reason": "unbalanced"}]

  def test_a_refusal_names_at_most_ten_vouchers(self) -> None:
    conflicts = [{"sourceId": f"A{n}", "voucher": f"A{n}"} for n in range(1, 13)]
    assert "A10 och 2 till" in append_conflict_refusal(conflicts).message
