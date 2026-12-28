"""The VAT close check over stored books: src/lib/reports/__tests__/vat-close-check-cash-method.test.ts,
vat-close-check-periodisk-sammanstallning.test.ts, vat-close-check-sanity.test.ts, vat-close-check-settlement-drift.test.ts and
vat-filing-verdict.test.ts. Every sentence and branch is held to Node in tests/parity/reports/test_parity_vat_close_check.py."""

from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from api.common.error_messages import get_error_message
from api.common.logger import create_test_logger
from api.reports import periodisk_sammanstallning, rc_basis_gaps, vat_close_check, vat_close_hints, vat_report, vat_settlement_account_drift
from api.reports.vat_close_check import compute_vat_close_check, get_scoped_reconciliation_status, vat_filing_verdict
from api.reports.vat_declaration import RUTOR, rc_input_totals_from_declaration
from api.reports.vat_declaration_checks import run_vat_declaration_checks
from api.reports.vat_filing_gate import is_filing_blocked, with_rc_basis_gap_findings
from api.reports.vat_report import compute_vat_report, compute_vat_report_with_rutor
from api.tests.reports.conftest import Books
from api.vat import kontantmetod_cutoff_vat_facts

Q3 = {"period_type": "quarterly", "year": 2026, "period": 3}
Q4 = {**Q3, "period": 4}
COMPLETE_CUTOFF: dict[str, Any] = {"incompleteYearEnds": [], "legacyCutoffPeriodEnds": []}


def quarterly(**columns: Any) -> dict[str, Any]:
  return {"moms_period": "quarterly", "vat_taxable_base_over_40m": False, "entity_type": "aktiebolag", "fiscal_year_start_month": 1, **columns}


@pytest_asyncio.fixture
async def filer(books: Books, accounted_sql: None) -> Books:
  """A quarterly filer under faktureringsmetoden with nothing booked."""
  await books.settings(**quarterly())
  return books


async def check(books: Books, args: dict[str, Any] = Q3) -> dict[str, Any]:
  return await compute_vat_close_check(books.session, books.company_id, args)


def finding(result: dict[str, Any], kind: str) -> dict[str, Any] | None:
  return next((b for b in result["blockers"] if b["kind"] == kind or b.get("check_code") == kind), None)


def found(result: dict[str, Any], kind: str) -> dict[str, Any]:
  blocker = finding(result, kind)
  assert blocker is not None, [b["kind"] for b in result["blockers"]]
  return blocker


@pytest.fixture
def warnings(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  records: list[dict[str, Any]] = []
  monkeypatch.setattr(vat_close_check, "log", create_test_logger("reports/vat-close-check", records))
  return records


def cutoff_facts(monkeypatch: pytest.MonkeyPatch, facts: dict[str, Any]) -> None:
  monkeypatch.setattr(kontantmetod_cutoff_vat_facts, "fetch_kontantmetod_cutoff_vat_facts", AsyncMock(return_value=facts))


async def supplier_invoices(books: Books, *days: str) -> None:
  """Registered, so unattested, supplier invoices of 1 250 kr each."""
  supplier = await books.insert("suppliers", name="Papper AB", supplier_type="swedish_business")
  for number, day in enumerate(days):
    amounts = {"subtotal": 1000, "vat_amount": 250, "total": 1250, "remaining_amount": 1250}
    named = {"supplier_id": supplier, "arrival_number": number + 1, "supplier_invoice_number": f"F{number}"}
    await books.insert("supplier_invoices", **named, **amounts, invoice_date=day, due_date="2027-01-30", status="registered")


@pytest.mark.asyncio
class TestKontantmetoden:
  @pytest_asyncio.fixture
  async def cash(self, filer: Books) -> Books:
    await filer.settings(**quarterly(accounting_method="cash"))
    return filer

  async def test_says_nothing_of_unattested_invoices_in_a_period_without_a_year_end(self, cash: Books) -> None:
    await supplier_invoices(cash, "2026-08-10", "2026-08-11")
    result = await check(cash)
    assert finding(result, "unapproved_supplier_invoices") is None
    assert "gnubok_approve_supplier_invoice" not in str(result["blockers"])
    assert result["ready_to_close"] is True

  async def test_blocks_the_year_end_on_the_cut_off_not_on_attest(self, cash: Books) -> None:
    await supplier_invoices(cash, "2026-11-10", "2026-11-11")
    result = await check(cash, Q4)
    assert finding(result, "unapproved_supplier_invoices") is None
    cutoff = found(result, "KONTANTMETOD_CUTOFF_INCOMPLETE")
    assert (cutoff["kind"], cutoff["severity"], cutoff["hint"]) == ("declaration_incomplete", "high", vat_close_hints.KONTANTMETOD_CUTOFF_HINT)
    assert "2026-12-31" in cutoff["message"]
    assert "gnubok_post_kontantmetod_cutoff" in cutoff["hint"]
    assert "gnubok_approve_supplier_invoice" not in str(result["blockers"])
    assert result["ready_to_close"] is False
    # The filing gate is unchanged: still a WARNING there (product decision 2026-10-03).
    assert ("KONTANTMETOD_CUTOFF_INCOMPLETE", "WARNING") in [(c["code"], c["status"]) for c in result["declaration_checks"]]

  async def test_lets_the_year_end_close_once_the_cut_off_is_booked(self, cash: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await supplier_invoices(cash, "2026-11-10", "2026-11-11")
    cutoff_facts(monkeypatch, COMPLETE_CUTOFF)
    result = await check(cash, Q4)
    assert finding(result, "KONTANTMETOD_CUTOFF_INCOMPLETE") is None
    assert [b for b in result["blockers"] if b["severity"] == "high"] == []
    assert result["ready_to_close"] is True

  async def test_fails_closed_when_the_cut_off_could_not_be_checked(self, cash: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    cutoff_facts(monkeypatch, {**COMPLETE_CUTOFF, "unavailable": True})
    result = await check(cash, Q4)
    assert found(result, "KONTANTMETOD_CUTOFF_INCOMPLETE")["severity"] == "high"
    assert result["ready_to_close"] is False

  async def test_faktureringsmetoden_still_blocks_on_unattested_invoices_of_the_period(self, filer: Books) -> None:
    await supplier_invoices(filer, "2026-06-30", "2026-07-01", "2026-09-30", "2026-10-01")
    result = await check(filer)
    blocker = found(result, "unapproved_supplier_invoices")
    assert (blocker["severity"], blocker["count"]) == ("high", 2)
    assert "gnubok_approve_supplier_invoice" in blocker["hint"]
    assert result["ready_to_close"] is False


@pytest.mark.asyncio
class TestThePeriodiskSammanstallningsSalesWithoutABuyer:
  async def test_a_ruta_39_sale_warns_and_the_summary_says_so(self, filer: Books) -> None:
    """The reported case (crm#1362)."""
    entry = await filer.verifikat("2026-07-22", ("1510", "1501.71", 0), ("3308", 0, "1501.71"), voucher_number=210)
    await filer.verifikat("2026-06-30", ("1510", 900, 0), ("3308", 0, 900))
    result = await check(filer)
    blocker = found(result, "unattributed_eu_sale")
    assert blocker["message"].startswith("Verifikat A210 (2026-07-22) bokför 1\xa0501,71\xa0kr på konto 3308 (ruta 39)")
    assert (blocker["severity"], blocker["count"], blocker["hint"]) == ("medium", 1, vat_close_hints.UNATTRIBUTED_EU_SALE_HINT)
    (sale,) = blocker["eu_sales"]
    assert (sale["journal_entry_id"], str(sale["amount"]), sale["message"]) == (entry, "1501.71", blocker["message"])
    # A service is owed a PS row only when the buyer has a VAT number and it is taxed in the buyer's country.
    assert result["ready_to_close"] is True
    assert "Periodisk sammanställning: 1 EU-försäljning i ruta 39 saknar köpare." in result["summary"]

  async def test_goods_without_a_buyer_block_summed_in_one_finding(self, filer: Books) -> None:
    await filer.settings(**quarterly(moms_period="monthly"))
    entries = [await filer.verifikat(day, ("1510", amount, 0), ("3108", 0, amount)) for day, amount in (("2026-09-03", 2500), ("2026-09-09", 4500))]
    result = await check(filer, {"period_type": "monthly", "year": 2026, "period": 9})
    blocker = found(result, "unattributed_eu_sale")
    assert (blocker["severity"], blocker["count"]) == ("high", 2)
    assert "2 verifikat bokför EU-försäljning av varor eller trepartshandel (ruta 35/38) på sammanlagt 7\xa0000\xa0kr" in blocker["message"]
    assert "ska alltid redovisas per köpare" in blocker["message"]
    assert sorted(sale["journal_entry_id"] for sale in blocker["eu_sales"]) == sorted(entries)
    assert result["ready_to_close"] is False
    assert "Klart för stängning" not in result["summary"]

  async def test_a_period_without_eu_sales_does_not_read_it(self, filer: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    read = AsyncMock()
    monkeypatch.setattr(periodisk_sammanstallning, "find_unattributed_eu_sales", read)
    await filer.verifikat("2026-08-01", ("1510", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250))
    result = await check(filer)
    read.assert_not_awaited()
    assert finding(result, "unattributed_eu_sale") is None

  async def test_every_sale_filed_under_a_buyer_is_no_finding(self, filer: Books) -> None:
    buyer = await filer.insert("customers", name="Kunde GmbH", customer_type="eu_business", country="DE", vat_number="DE123456789")
    invoice = await filer.invoice(buyer, "1", 1501.71)
    await filer.verifikat("2026-07-22", ("1510", "1501.71", 0), ("3308", 0, "1501.71"), source_type="invoice_created", source_id=invoice)
    result = await check(filer)
    assert result["rutor"]["ruta39"] > 0
    assert finding(result, "unattributed_eu_sale") is None
    assert "Periodisk sammanställning" not in result["summary"]

  async def test_a_failed_read_is_said(self, filer: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(periodisk_sammanstallning, "find_unattributed_eu_sales", AsyncMock(side_effect=RuntimeError("boom")))
    await filer.verifikat("2026-07-22", ("1510", "1501.71", 0), ("3308", 0, "1501.71"))
    result = await check(filer)
    blocker = found(result, "unattributed_eu_sale")
    assert (blocker["severity"], blocker["count"]) == ("medium", 0)
    assert "kunde inte stämmas av mot rutorna 35, 38 och 39" in blocker["message"]
    assert result["ready_to_close"] is True
    assert "Periodisk sammanställning kunde inte stämmas av." in result["summary"]


@pytest.mark.asyncio
class TestSanityComparesRateSharesWithThePreviousPeriod:
  @pytest_asyncio.fixture
  async def lodging(self, filer: Books) -> Books:
    """The same ruta 05 in Q2 and Q3, but the lodging moved from 12 % to 25 %."""
    await filer.verifikat("2026-08-01", ("1510", 625_000, 0), ("3001", 0, 500_000), ("2611", 0, 125_000))
    before = (("3001", 0, 100_000), ("3002", 0, 400_000), ("2611", 0, 25_000), ("2621", 0, 48_000))
    await filer.verifikat("2026-05-01", ("1510", 573_000, 0), *before)
    return filer

  async def test_flags_lodging_moved_from_12_to_25_percent_advisory_only(self, lodging: Books) -> None:
    result = await check(lodging)
    ratios = result["sanity"]["ratios"]
    assert ratios["previous_period_compared"] is True
    assert ratios["rate_shares"] == {"current": {"25": 100, "12": 0, "6": 0}, "previous": {"25": 20, "12": 80, "6": 0}}
    shifts = [(a["kind"], a.get("rate"), a["delta_pct"]) for a in result["sanity"]["anomalies"]]
    assert shifts == [("rate_share_shift", "25", 80), ("rate_share_shift", "12", -80)]
    assert finding(result, "rate_share_shift") is None

  async def test_logs_a_previous_period_it_cannot_read(self, lodging: Books, monkeypatch: pytest.MonkeyPatch, warnings: list[dict[str, Any]]) -> None:
    compute = vat_report.compute_vat_declaration

    async def not_q2(session: Any, company_id: Any, period_type: str, year: int, period: int) -> Any:
      if period == 2:
        raise RuntimeError("canceling statement due to statement timeout")
      return await compute(session, company_id, period_type, year, period)

    monkeypatch.setattr(vat_report, "compute_vat_declaration", not_q2)
    result = await check(lodging)
    assert result["sanity"]["anomalies"] == []
    assert result["sanity"]["ratios"]["previous_period_compared"] is False
    assert result["sanity"]["ratios"]["rate_shares"]["previous"] is None
    assert result["rutor"]["ruta10"] == 125_000
    (warning,) = [r for r in warnings if r["msg"] == "previous VAT period unavailable, sanity comparison skipped"]
    assert warning["level"] == "warn"
    assert "statement timeout" in str(warning)


@pytest.mark.asyncio
class TestMomsLeftOnTheSettlementAccounts:
  @pytest_asyncio.fixture
  async def settled(self, filer: Books, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """2650: January's moms was charged and booked, March's never was, and September's is not due yet."""
    monkeypatch.setattr(vat_close_check, "today_iso_stockholm", lambda: "2026-11-16")
    await filer.settings(**quarterly(moms_period="monthly"))
    entries = {}
    for number, day, debit, credit in ((4, "2026-01-31", 0, 3000), (9, "2026-03-12", 3000, 0), (14, "2026-03-31", 0, 5200), (41, "2026-09-30", 0, 2100)):
      entries[f"A-{number}"] = await filer.verifikat(day, ("2650", debit, credit), ("2999", credit, debit), voucher_number=number)
    return entries

  async def month(self, books: Books, period: int) -> dict[str, Any]:
    return await check(books, {"period_type": "monthly", "year": 2026, "period": period})

  async def test_describes_the_books_today_whatever_period_is_asked_for(self, filer: Books, settled: dict[str, str]) -> None:
    april, october = await self.month(filer, 4), await self.month(filer, 10)
    drift = found(april, "earlier_vat_on_settlement_account")
    assert found(october, "earlier_vat_on_settlement_account") == drift
    assert (drift["severity"], drift["count"], drift["as_of"]) == ("medium", 1, "2026-11-16")
    assert "per 2026-11-16, oavsett vilken period kontrollen gäller" in drift["message"]
    assert april["ready_to_close"] is True

  async def test_names_the_balance_and_the_verifikat_it_comes_from(self, filer: Books, settled: dict[str, str]) -> None:
    drift = found(await self.month(filer, 10), "earlier_vat_on_settlement_account")
    # 3 000 - 3 000 + 5 200 + 2 100 = 7 300, of which September's 2 100 is inside the window.
    assert "5\xa0200\xa0kr av saldot 7\xa0300\xa0kr på 2650" in drift["message"]
    assert "A-14 2026-03-31: 5\xa0200\xa0kr" in drift["message"]
    source = {"journal_entry_id": settled["A-14"], "voucher_label": "A-14", "entry_date": "2026-03-31"}
    assert drift["settlement_accounts"] == [
      {
        "account_number": "2650",
        "balance": 7300,
        "counted_from": None,
        "window_start": "2026-06-20",
        "recent": 2100,
        "older": 5200,
        "inherited": 0,
        "drift": 5200,
        "entries": [{**source, "amount": 5200, "counted": 5200, "opening_balance": False}],
        "unattributed": 0,
        "entry_count": 1,
      }
    ]

  async def test_leaves_the_finding_out_when_the_accounts_cannot_be_read(
    self, filer: Books, settled: dict[str, str], monkeypatch: pytest.MonkeyPatch, warnings: list[dict[str, Any]]
  ) -> None:
    timeout = AsyncMock(side_effect=RuntimeError("canceling statement due to statement timeout"))
    monkeypatch.setattr(vat_settlement_account_drift, "fetch_entries_with_account_lines", timeout)
    result = await self.month(filer, 10)
    assert finding(result, "earlier_vat_on_settlement_account") is None
    assert result["ready_to_close"] is True
    (warning,) = [r for r in warnings if r["msg"] == "settlement account drift unavailable"]
    assert warning["level"] == "warn"
    assert "statement timeout" in str(warning)

  async def test_an_ingaende_balans_and_the_last_import_split_what_built_up_since(self, filer: Books, settled: dict[str, str]) -> None:
    """Not in the original suites: the reads behind the pure ageing its own suite holds."""
    await filer.verifikat("2025-12-31", ("2650", 0, 4000), ("2999", 4000, 0), voucher_number=49)
    await filer.verifikat("2026-01-01", ("2650", 0, 4000), ("2999", 4000, 0), source_type="opening_balance", voucher_number=50)
    await filer.verifikat("2026-07-15", ("1510", 10, 0), ("2999", 0, 10), source_type="import", voucher_number=51)
    drift = await vat_settlement_account_drift.compute_settlement_account_drift(filer.session, filer.company_id, "2026-11-16")
    payable = drift["payable"]
    # The balance counts from the ingående balans, 4 000 + 7 300. At the import, 2026-07-15, March's moms was still recent.
    assert (payable["balance"], payable["counted_from"], payable["older"], payable["inherited"]) == (11_300, "2026-01-01", 9200, 4000)
    assert [(e["journal_entry_id"], e["counted"]) for e in payable["entries"]] == [(settled["A-14"], 5200)]
    assert drift["receivable"]["balance"] == 0


def declaration(rutor: dict[str, int], **extra: Any) -> dict[str, Any]:
  return {
    "period": {"type": "quarterly", "year": 2026, "period": 2, "start": "2026-04-01", "end": "2026-06-30"},
    "rutor": {**dict.fromkeys(RUTOR, 0), **{f"ruta{box}": amount for box, amount in rutor.items()}},
    "rcInputAccountTotals": {"2645": {"debit": 250, "credit": 0}, "2647": {"debit": 0, "credit": 0}},
    "rcBasisByRate": {"r25": 0, "r12": 0, "r6": 0},
    "revenueAccountsWithoutRuta": [],
    **extra,
  }


# Fiktiv moms 25 % on 2614 and its deduction on 2645, but no basbelopp in rutor 20-24: the FK004 shape Skatteverket rejects.
FK004 = declaration({"30": 250, "48": 250})
COMPLETE = declaration({"05": 1000, "10": 250, "21": 1000, "30": 250, "48": 250, "49": 250}, rcBasisByRate={"r25": 1000, "r12": 0, "r6": 0})


@pytest.mark.asyncio
class TestVatFilingVerdict:
  @pytest.fixture
  def gaps(self, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    scan = AsyncMock(return_value=[])
    monkeypatch.setattr(rc_basis_gaps, "find_rc_basis_gaps", scan)
    return scan

  async def verdict(self, books: Books, of: dict[str, Any], **options: Any) -> Any:
    return await vat_filing_verdict(books.session, books.company_id, of, **options)

  async def test_blocks_fiktiv_moms_without_basbelopp(self, books: Books, gaps: AsyncMock) -> None:
    verdict = await self.verdict(books, FK004)
    assert verdict["blocked"] is True
    assert ("RC_BASIS_MISSING", "ERROR") in [(c["code"], c["status"]) for c in verdict["checks"]]

  async def test_lets_a_complete_declaration_through(self, books: Books, gaps: AsyncMock) -> None:
    assert await self.verdict(books, COMPLETE) == {"checks": [], "blocked": False, "gaps": []}

  async def test_hands_back_the_scanned_gaps_and_none_when_the_scan_failed(self, books: Books, gaps: AsyncMock) -> None:
    gaps.return_value = [{"entryId": "je-1", "rcOutputAccount": "2614", "rcOutputAmount": 25, "missingBasisAmount": 100}]
    assert (await self.verdict(books, COMPLETE))["gaps"] == gaps.return_value
    gaps.side_effect = RuntimeError("db down")
    assert (await self.verdict(books, COMPLETE))["gaps"] is None

  async def test_blocks_on_gaps_when_the_period_identity_is_broken_too(self, books: Books, gaps: AsyncMock) -> None:
    gaps.return_value = [{"entryId": "je-1"}, {"entryId": "je-2"}]
    assert (await self.verdict(books, FK004))["blocked"] is True

  async def test_a_failed_scan_is_a_warning_not_a_pass_and_not_a_block(self, books: Books, gaps: AsyncMock) -> None:
    gaps.side_effect = RuntimeError("db down")
    verdict = await self.verdict(books, COMPLETE)
    assert (verdict["blocked"], [c["status"] for c in verdict["checks"]]) == (False, ["WARNING"])

  async def test_scans_the_period_the_declaration_covers(self, books: Books, gaps: AsyncMock) -> None:
    await self.verdict(books, COMPLETE, fiscal_period_id="fp-1")
    gaps.assert_awaited_once_with(books.session, books.company_id, "quarterly", 2026, 2, fiscal_period_id="fp-1")

  @pytest.mark.parametrize(("of", "count"), [(FK004, 0), (COMPLETE, 0), (COMPLETE, 3), (FK004, 2)])
  async def test_is_the_verdict_the_web_computes(self, books: Books, gaps: AsyncMock, of: dict[str, Any], count: int) -> None:
    gaps.return_value = [{"entryId": f"je-{n}"} for n in range(count)]
    verdict = await self.verdict(books, of)
    in_the_web = with_rc_basis_gap_findings(
      run_vat_declaration_checks(of["rutor"], rc_input_totals_from_declaration(of), {"revenueAccountsWithoutRuta": of["revenueAccountsWithoutRuta"]}),
      {"status": "scanned", "gapCount": count},
      {"rutor": of["rutor"], "rcBasisByRate": of["rcBasisByRate"]},
    )
    assert verdict["checks"] == in_the_web
    assert verdict["blocked"] is is_filing_blocked(in_the_web)


@pytest.mark.asyncio
class TestTheReadsOfTheReport:
  """Not in the original suites: what parity's stand-ins answer for, read from the books."""

  async def test_the_ledger_scan_blocks_the_close_and_the_filing(self, filer: Books) -> None:
    entry = await filer.verifikat("2026-08-01", ("2645", 250, 0), ("2614", 0, 250))
    report = await compute_vat_report_with_rutor(filer.session, filer.company_id, Q3)
    verdict = await vat_filing_verdict(filer.session, filer.company_id, report.declaration)
    assert (verdict["blocked"], [gap["entryId"] for gap in verdict["gaps"] or []]) == (True, [entry])
    result = await check(filer)
    assert found(result, "RC_BASIS_MISSING")["hint"] == vat_close_hints.RC_BASIS_MISSING_HINT
    assert result["summary"].startswith("Inte klart: deklarationsunderlaget är ofullständigt (1 fel)")

  async def test_names_the_verifikat_left_out_as_momsredovisning(self, filer: Books) -> None:
    sale = (("1510", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250))
    await filer.verifikat("2026-08-01", *sale)
    to_2650, to_1630 = (("2611", 100, 0), ("2650", 0, 100)), (("2611", 150, 0), ("1630", 0, 150))
    for day, lines, columns in (
      ("2026-09-30", to_1630, {"voucher_number": 9}),
      ("2026-09-30", to_2650, {"voucher_number": 14}),
      ("2026-09-15", to_2650, {"voucher_number": 20, "source_type": "vat_settlement", "status": "reversed"}),
      ("2026-10-01", to_2650, {"voucher_number": 30, "source_type": "vat_settlement"}),
    ):
      await filer.verifikat(day, *lines, **columns)
    report = await compute_vat_report(filer.session, filer.company_id, Q3)
    left_out = report["excluded_settlement_entries"]
    named = [(e["voucher_label"], e["detected_by"]) for e in left_out["entries"]]
    assert named == [("A-20", "tagged"), ("A-9", "tax_account_shape"), ("A-14", "net_account_shape")]
    assert (left_out["count"], left_out["truncated"], report["net_filed"], report["summary"]) == (3, False, 250, "Moms att betala: 250 kr")
    assert report["data_status"] is not None
    blocker = found(await check(filer), "momsredovisning_entries_excluded")
    assert (blocker["severity"], blocker["count"]) == ("low", 2)

  async def test_orders_one_days_momsredovisningar_by_label_as_the_swedish_collation_reads_it(self, filer: Books) -> None:
    for series in ("Ä", "A10", "10", "Å", "2", "A2"):
      await filer.verifikat("2026-09-30", ("2611", 100, 0), ("2650", 0, 100), voucher_series=series, voucher_number=1)
    left_out = (await compute_vat_report(filer.session, filer.company_id, Q3))["excluded_settlement_entries"]
    assert [e["voucher_label"] for e in left_out["entries"]] == ["2-1", "10-1", "A2-1", "A10-1", "Å-1", "Ä-1"]

  async def test_an_unbooked_bank_row_and_a_verifikat_without_underlag(self, filer: Books) -> None:
    await filer.insert("transactions", date="2026-08-02", description="Kortköp", amount=-100, currency="SEK")
    await filer.verifikat("2026-08-03", ("5410", 5000, 0), ("2440", 0, 5000))
    await filer.verifikat("2026-08-03", ("5410", 3999, 0), ("2440", 0, 3999))
    result = await check(filer)
    assert found(result, "uncategorized_transactions")["count"] == 1
    assert found(result, "missing_high_value_receipts")["message"] == "1 verifikat över 4000 kr saknar underlag"

  async def test_a_period_of_another_cadence_has_no_deadline(self, filer: Books) -> None:
    result = await check(filer, {"period_type": "monthly", "year": 2026, "period": 8})
    assert result["payment"] == {"net_due": 0, "direction": "zero", "deadline": None, "deadline_label": None, "moms_period": "quarterly"}
    assert finding(result, "deadline_unavailable") is None
    assert "period_type=quarterly" in found(result, "not_declaration_period")["hint"]

  async def test_refuses_an_account_the_company_has_no_cash_account_on(self, filer: Books) -> None:
    with pytest.raises(Exception, match="Okänt kassakonto 1931") as refused:
      await get_scoped_reconciliation_status(filer.session, filer.company_id, None, None, "1931")
    assert get_error_message(refused.value)
    assert getattr(refused.value, "code", None) == "CASH_ACCOUNT_NOT_FOUND"
