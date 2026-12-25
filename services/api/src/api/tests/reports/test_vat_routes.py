"""Ports of src/app/api/reports/vat-declaration/{.,eskd,filings,pdf,rc-basis-gaps}/__tests__/route.test.ts, over a real company's
books where the TS mocked the declaration."""

from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from api.models.user import User
from api.reports import rc_basis_gaps, vat_declaration
from api.tests.reports.conftest import Books, pdf_text
from api.vat import filed_period_changes, filing_record_store, kontantmetod_cutoff_vat_facts, rc_basis_supplier_default
from sqlalchemy import text

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("accounted_sql")]

VAT = "/reports/vat-declaration"
FILINGS = f"{VAT}/filings"
GAPS = f"{VAT}/rc-basis-gaps"
Q3 = {"periodType": "quarterly", "year": "2026", "period": "3"}
Q2 = {"period_type": "quarterly", "year": "2026", "period": "2"}
FILED = {"period_type": "quarterly", "year": 2026, "period": 2, "filed_on": "2026-08-10"}
CUTOFF_FACTS = {"incompleteYearEnds": [{"fiscal_period_id": "fp-2026", "period_end": "2026-12-31"}], "legacyCutoffPeriodEnds": []}
JANUARY = {"periodType": "monthly", "year": "2026", "period": "1"}


def replace(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, answer: Any) -> AsyncMock:
  made = AsyncMock(side_effect=answer) if isinstance(answer, Exception) else AsyncMock(return_value=answer)
  monkeypatch.setattr(module, name, made)
  return made


def code(res: httpx.Response) -> tuple[int, str]:
  return res.status_code, res.json()["error"]["code"]


@pytest_asyncio.fixture
async def q3(books: Books) -> Books:
  """100 000 kr of sales at 25 % over two invoices, and 3 200 kr of input VAT over three bank transactions."""
  for _ in range(2):
    await books.verifikat("2026-07-15", ("1510", 62500, 0), ("3001", 0, 50000), ("2611", 0, 12500), source_type="invoice_created")
  for net in (1000, 1200, 1000):
    await books.verifikat("2026-08-20", ("2641", net, 0), ("1930", 0, net), source_type="bank_transaction")
  return books


class TestVatDeclaration:
  async def test_returns_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    calculate = replace(monkeypatch, vat_declaration, "calculate_vat_declaration", {})
    assert (await anonymous.get(VAT, params=Q3)).status_code == 401
    calculate.assert_not_awaited()

  async def test_returns_400_when_required_params_are_missing(self, client: httpx.AsyncClient, books: Books) -> None:
    assert code(await client.get(VAT)) == (400, "VAT_REPORT_MISSING_PARAMS")

  async def test_returns_400_for_an_invalid_period_type(self, client: httpx.AsyncClient, books: Books) -> None:
    assert code(await client.get(VAT, params={**Q3, "periodType": "weekly"})) == (400, "VAT_REPORT_INVALID_PERIOD_TYPE")

  async def test_returns_400_for_an_invalid_year(self, client: httpx.AsyncClient, books: Books) -> None:
    for year in ("1999", "2101", "x"):
      assert code(await client.get(VAT, params={**Q3, "year": year})) == (400, "VAT_REPORT_INVALID_YEAR")

  async def test_returns_400_for_out_of_range_periods_per_period_type(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calculate = replace(monkeypatch, vat_declaration, "calculate_vat_declaration", {})
    for period_type, period, allowed in (("monthly", "13", "1-12"), ("quarterly", "5", "1-4"), ("yearly", "2", "1"), ("monthly", "0", "1-12")):
      res = await client.get(VAT, params={"periodType": period_type, "year": "2026", "period": period})
      assert code(res) == (400, "VAT_REPORT_INVALID_PERIOD")
      assert res.json()["error"]["details"]["allowed"] == allowed
    assert code(await client.get(VAT, params={**Q3, "period": "x"})) == (400, "VAT_REPORT_INVALID_PERIOD")
    calculate.assert_not_awaited()

  async def test_happy_path_quarterly_ore_exact_rutor(self, client: httpx.AsyncClient, q3: Books) -> None:
    res = await client.get(VAT, params=Q3)
    assert res.status_code == 200
    data = res.json()["data"]
    assert [data["rutor"][ruta] for ruta in ("ruta05", "ruta10", "ruta48", "ruta49")] == [100000, 25000, 3200, 21800]
    assert data["breakdown"]["invoices"]["base25"] == 100000
    assert (data["invoiceCount"], data["transactionCount"], data["periodLabel"]) == (2, 3, "Kvartal 3 2026")
    assert data["period"] == {"type": "quarterly", "year": 2026, "period": 3, "start": "2026-07-01", "end": "2026-09-30"}

  async def test_the_cutoff_facts_are_absent_for_a_company_that_does_not_use_kontantmetoden(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    read = replace(monkeypatch, kontantmetod_cutoff_vat_facts, "fetch_kontantmetod_cutoff_vat_facts", None)
    res = await client.get(VAT, params={**Q3, "period": "4"})
    assert res.status_code == 200
    assert "kontantmetodCutoff" not in res.json()["data"]
    assert read.await_args is not None
    assert read.await_args.args[1:] == (books.company_id, "2026-10-01", "2026-12-31")

  async def test_carries_the_cutoff_facts(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    facts = CUTOFF_FACTS
    replace(monkeypatch, kontantmetod_cutoff_vat_facts, "fetch_kontantmetod_cutoff_vat_facts", facts)
    data = (await client.get(VAT, params={**Q3, "period": "4"})).json()["data"]
    assert data["kontantmetodCutoff"] == facts

  async def test_happy_path_monthly(self, client: httpx.AsyncClient, q3: Books) -> None:
    data = (await client.get(VAT, params={"periodType": "monthly", "year": "2026", "period": "7"})).json()["data"]
    assert (data["rutor"]["ruta49"], data["periodLabel"]) == (25000, "Juli 2026")
    assert (data["period"]["start"], data["period"]["end"]) == ("2026-07-01", "2026-07-31")

  async def test_carries_both_reverse_charge_input_accounts_zeros_included(self, client: httpx.AsyncClient, q3: Books) -> None:
    data = (await client.get(VAT, params=Q3)).json()["data"]
    assert data["rcInputAccountTotals"] == {"2645": {"debit": 0, "credit": 0}, "2647": {"debit": 0, "credit": 0}}

  async def test_carries_what_the_sharp_rc_input_check_reads(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.verifikat("2026-01-10", ("4535", 200000, 0), ("2614", 0, 50000), ("2641", 60000, 0), ("1930", 0, 210000))
    data = (await client.get(VAT, params=JANUARY)).json()["data"]
    assert (data["rutor"]["ruta30"], data["rutor"]["ruta48"]) == (50000, 60000)
    assert data["rcInputAccountTotals"]["2645"] == {"debit": 0, "credit": 0}

  @pytest.mark.needs_stub("api.reports.vat_declaration_checks.run_vat_declaration_checks")
  async def test_the_response_alone_gives_the_client_its_checks(
    self, client: httpx.AsyncClient, q3: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """The checks of the three TS cases above."""
    from api.reports.vat_declaration_checks import run_vat_declaration_checks

    ordinary = (await client.get(VAT, params=Q3)).json()["data"]
    assert run_vat_declaration_checks(ordinary["rutor"], ordinary["rcInputAccountTotals"]) == []
    await q3.verifikat("2026-01-10", ("4535", 200000, 0), ("2614", 0, 50000), ("2641", 60000, 0), ("1930", 0, 210000))
    masked = (await client.get(VAT, params=JANUARY)).json()["data"]
    checks = run_vat_declaration_checks(masked["rutor"], masked["rcInputAccountTotals"])
    mismatch = next(check for check in checks if check["code"] == "RC_INPUT_VAT_MISMATCH")
    assert mismatch["status"] == "WARNING"
    assert "50 000 kr saknas" in " ".join(mismatch["message"].split())
    # Ruta 48 alone is silent: ordinary input VAT hides the missing calculated one.
    assert run_vat_declaration_checks(masked["rutor"], {}) == []
    replace(monkeypatch, kontantmetod_cutoff_vat_facts, "fetch_kontantmetod_cutoff_vat_facts", CUTOFF_FACTS)
    cutoff = (await client.get(VAT, params={**Q3, "period": "4"})).json()["data"]
    checks = run_vat_declaration_checks(cutoff["rutor"], cutoff["rcInputAccountTotals"], {"kontantmetodCutoff": cutoff["kontantmetodCutoff"]})  # type: ignore[call-arg]
    assert [(check["code"], check["status"]) for check in checks] == [("KONTANTMETOD_CUTOFF_INCOMPLETE", "WARNING")]

  async def test_returns_the_generation_failed_envelope_when_the_read_fails(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, vat_declaration, "fetch_vat_account_totals", RuntimeError("connection reset"))
    assert code(await client.get(VAT, params=Q3)) == (500, "VAT_REPORT_GENERATION_FAILED")


class TestEskd:
  URL = f"{VAT}/eskd"

  async def test_returns_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(self.URL, params=Q3)).status_code == 401

  async def test_returns_400_when_period_params_are_missing(self, client: httpx.AsyncClient, books: Books) -> None:
    for params, message in (
      ({}, "periodType, year, and period are required"),
      ({**Q3, "periodType": "weekly"}, "Invalid periodType"),
      ({**Q3, "year": "x"}, "Invalid year or period"),
    ):
      res = await client.get(self.URL, params=params)
      assert (res.status_code, res.json()) == (400, {"error": message})

  async def test_returns_404_when_company_settings_are_missing(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": books.company_id})
    assert code(await client.get(self.URL, params=Q3)) == (404, "VAT_ESKD_SETTINGS_MISSING")

  async def test_returns_400_when_the_org_number_is_missing_or_invalid(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calculate = replace(monkeypatch, vat_declaration, "calculate_vat_declaration", {})
    await books.session.execute(text("UPDATE companies SET org_number = NULL WHERE id = :c"), {"c": books.company_id})
    for org_number in (None, "12345"):
      await books.settings(org_number=org_number)
      assert code(await client.get(self.URL, params=Q3)) == (400, "VAT_ESKD_ORG_NUMBER_INVALID")
    calculate.assert_not_awaited()

  async def test_returns_an_eskd_xml_attachment(self, client: httpx.AsyncClient, q3: Books, ledger_leases: list[str]) -> None:
    res = await client.get(self.URL, params=Q3)
    assert res.status_code == 200
    assert res.headers["Content-Type"] == "application/xml; charset=ISO-8859-1"
    assert "momsdeklaration-2026-07-01--2026-09-30.xml" in res.headers["Content-Disposition"]
    for part in ('<eSKDUpload Version="6.0">', "<OrgNr>556677-8899</OrgNr>", "<Period>202609</Period>", "<MomsBetala>21800</MomsBetala>"):
      assert part in res.text
    assert len(ledger_leases) == 1

  async def test_refuses_a_rakenskapsar_that_is_not_the_companys(self, client: httpx.AsyncClient, books: Books) -> None:
    yearly = {"periodType": "yearly", "year": "2026", "period": "1"}
    assert code(await client.get(self.URL, params={**yearly, "fiscal_period_id": str(uuid4())})) == (404, "FISCAL_PERIOD_NOT_FOUND")
    assert (await client.get(self.URL, params={**yearly, "fiscal_period_id": str(books.period_id)})).status_code == 200

  async def test_names_the_rakenskapsar_that_exist_when_none_ends_in_the_year(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.get(self.URL, params={"periodType": "yearly", "year": "2031", "period": "1"})
    assert code(res) == (404, "VAT_REPORT_FISCAL_YEAR_NOT_FOUND")
    assert "2026-01-01..2026-12-31" in res.json()["error"]["message_en"]


class TestPdf:
  URL = f"{VAT}/pdf"

  async def test_returns_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(self.URL, params=Q3)).status_code == 401

  async def test_returns_400_when_period_params_are_missing(self, client: httpx.AsyncClient, books: Books) -> None:
    assert (await client.get(self.URL)).status_code == 400

  async def test_returns_404_when_company_settings_are_missing(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": books.company_id})
    res = await client.get(self.URL, params=Q3)
    assert (res.status_code, res.json()) == (404, {"error": "Företagsinställningar saknas"})

  async def test_returns_a_pdf_attachment(self, client: httpx.AsyncClient, q3: Books, ledger_leases: list[str]) -> None:
    res = await client.get(self.URL, params=Q3)
    assert (res.status_code, res.headers["Content-Type"]) == (200, "application/pdf")
    assert "momsdeklaration-2026-07-01--2026-09-30.pdf" in res.headers["Content-Disposition"]
    printed = pdf_text(res)
    assert "Momsdeklaration Kvartal 3 2026" in printed
    assert "Moms att betala 21 800" in printed
    assert len(ledger_leases) == 1


class TestListFilings:
  async def test_returns_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(FILINGS)).status_code == 401

  async def test_returns_the_filing_records_with_what_changed_each_period_after_it_was_filed(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    records = [
      {"tax_period": "2025/2026", "changed_after_filing": {"rutor_change": {"ruta48": 162, "ruta49": -162}, "verifikat": [{"voucher": "A18"}]}},
      {"tax_period": "2026-Q2", "changed_after_filing": None},
    ]
    listed = replace(monkeypatch, filed_period_changes, "list_vat_filings_with_changes", records)
    res = await client.get(FILINGS)
    assert (res.status_code, res.json()) == (200, {"data": records})
    assert listed.await_args is not None
    assert listed.await_args.args[1:] == (books.company_id,)


class TestMarkFiling:
  async def test_returns_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.post(FILINGS, json=FILED)).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.role("viewer")
    assert (await client.post(FILINGS, json=FILED)).status_code == 403
    assert (await client.get(FILINGS)).json() == {"data": []}

  async def test_returns_400_for_a_quarterly_period_outside_1_4(self, client: httpx.AsyncClient, books: Books) -> None:
    assert (await client.post(FILINGS, json={**FILED, "period": 7})).status_code == 400

  async def test_returns_400_for_a_yearly_period_other_than_1_or_a_missing_filed_on(self, client: httpx.AsyncClient, books: Books) -> None:
    assert (await client.post(FILINGS, json={**FILED, "period_type": "yearly", "period": 2})).status_code == 400
    assert (await client.post(FILINGS, json={k: v for k, v in FILED.items() if k != "filed_on"})).status_code == 400
    assert (await client.get(FILINGS)).json() == {"data": []}

  async def test_maps_a_store_refusal_to_its_structured_error(self, client: httpx.AsyncClient, books: Books) -> None:
    assert code(await client.post(FILINGS, json={**FILED, "filed_on": "2099-01-01"})) == (400, "VAT_FILING_DATE_IN_FUTURE")

  async def test_answers_409_when_the_store_loses_a_concurrent_update(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, filing_record_store, "mark_vat_period_filed", {"ok": False, "code": "CONFLICT"})
    assert code(await client.post(FILINGS, json=FILED)) == (409, "CONFLICT")

  async def test_records_the_filing_and_returns_the_record(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.post(FILINGS, json={**FILED, "reference": "KV-1"})
    assert res.status_code == 200
    body = res.json()
    assert (body["data"]["reference"], body["data"]["tax_period"], body["data"]["filed_on"]) == ("KV-1", "2026-Q2", "2026-08-10")
    assert (body["created"], body["changed"]) == (True, True)
    assert [row["tax_period"] for row in (await client.get(FILINGS)).json()["data"]] == ["2026-Q2"]
    # Omitted keeps the reference, null clears it.
    kept = (await client.post(FILINGS, json=FILED)).json()
    assert (kept["data"]["reference"], kept["created"], kept["changed"]) == ("KV-1", False, True)
    assert (await client.post(FILINGS, json={**FILED, "reference": None})).json()["data"]["reference"] is None

  async def test_marks_a_rakenskapsar_as_filed_named_by_the_year_it_ends(
    self, client: httpx.AsyncClient, books: Books, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    record = {"tax_period": "2025/2026", "period_type": "yearly"}
    mark = replace(monkeypatch, filing_record_store, "mark_vat_period_filed", {"ok": True, "record": record, "created": True, "changed": True})
    res = await client.post(FILINGS, json={"period_type": "yearly", "year": 2026, "period": 1, "filed_on": "2026-08-20"})
    assert (res.status_code, res.json()["data"]) == (200, record)
    assert mark.await_args is not None
    asked = {"periodType": "yearly", "year": 2026, "period": 1, "filedOn": "2026-08-20", "userId": user.id}
    assert mark.await_args.args[1:] == (books.company_id, asked)


class TestUnmarkFiling:
  async def test_returns_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.delete(FILINGS, params=Q2)).status_code == 401

  async def test_returns_400_for_an_invalid_query(self, client: httpx.AsyncClient, books: Books) -> None:
    assert (await client.delete(FILINGS, params={**Q2, "period": "x"})).status_code == 400

  async def test_returns_404_when_the_period_has_no_filing_record(self, client: httpx.AsyncClient, books: Books) -> None:
    assert code(await client.delete(FILINGS, params=Q2)) == (404, "VAT_FILING_NOT_FOUND")

  async def test_returns_409_for_a_skatteverket_confirmed_period(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, filing_record_store, "unmark_vat_period_filed", {"ok": False, "code": "VAT_FILING_CONFIRMED_BY_SKATTEVERKET"})
    assert code(await client.delete(FILINGS, params=Q2)) == (409, "VAT_FILING_CONFIRMED_BY_SKATTEVERKET")

  async def test_unmarks_a_manual_filing(self, client: httpx.AsyncClient, books: Books) -> None:
    marked = (await client.post(FILINGS, json=FILED)).json()["data"]
    res = await client.delete(FILINGS, params=Q2)
    assert (res.status_code, res.json()) == (200, {"data": {"deadline_id": marked["deadline_id"]}})
    assert (await client.get(FILINGS)).json() == {"data": []}

  async def test_refuses_to_unmark_a_skatteverket_confirmed_rakenskapsar(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    refusal = {"ok": False, "code": "VAT_FILING_CONFIRMED_BY_SKATTEVERKET"}
    unmark = replace(monkeypatch, filing_record_store, "unmark_vat_period_filed", refusal)
    assert (await client.delete(FILINGS, params={"period_type": "yearly", "year": "2026", "period": "1"})).status_code == 409
    assert unmark.await_args is not None
    assert unmark.await_args.args[1:] == (books.company_id, {"periodType": "yearly", "year": 2026, "period": 1})

  async def test_answers_404_when_the_rakenskapsar_has_no_filing_record(self, client: httpx.AsyncClient, books: Books) -> None:
    assert (await client.delete(FILINGS, params={"period_type": "yearly", "year": "2026", "period": "1"})).status_code == 404


class TestRcBasisGaps:
  PERIOD: dict[str, str] = {"periodType": "quarterly", "year": "2026", "period": "2"}

  async def test_returns_401_when_unauthenticated(self, anonymous: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    find = replace(monkeypatch, rc_basis_gaps, "find_rc_basis_gaps", [])
    assert (await anonymous.get(GAPS, params=self.PERIOD)).status_code == 401
    find.assert_not_awaited()

  async def test_returns_400_when_period_params_are_missing(self, client: httpx.AsyncClient, books: Books) -> None:
    assert code(await client.get(GAPS, params={"periodType": "quarterly"})) == (400, "VAT_REPORT_MISSING_PARAMS")
    assert code(await client.get(GAPS, params={**self.PERIOD, "period": "x"})) == (400, "VAT_REPORT_INVALID_PERIOD")

  async def test_returns_400_for_an_invalid_period_type(self, client: httpx.AsyncClient, books: Books) -> None:
    assert code(await client.get(GAPS, params={**self.PERIOD, "periodType": "weekly"})) == (400, "VAT_REPORT_INVALID_PERIOD_TYPE")

  async def test_returns_the_detected_gaps(self, client: httpx.AsyncClient, books: Books) -> None:
    entry = await books.verifikat("2026-05-20", ("6540", 2109.16, 0), ("2645", 527.29, 0), ("2614", 0, 527.29), ("1930", 0, 2109.16))
    res = await client.get(GAPS, params=self.PERIOD)
    assert res.status_code == 200
    (gap,) = res.json()["data"]["gaps"]
    assert (gap["entryId"], gap["voucherNumber"], gap["voucherSeries"], gap["entryDate"]) == (entry, 1, "A", "2026-05-20")
    assert (gap["rcOutputAccount"], gap["rcOutputAmount"], gap["missingBasisAmount"], gap["rate"]) == ("2614", 527.29, 2109.16, 0.25)
    # No country signal: the picker starts empty, never on EU.
    assert gap["supplierDefault"] is None

  async def test_forwards_fiscal_period_id_for_yearly_declarations(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    find = replace(monkeypatch, rc_basis_gaps, "find_rc_basis_gaps", [])
    res = await client.get(GAPS, params={"periodType": "yearly", "year": "2026", "period": "1", "fiscal_period_id": "fp-1"})
    assert (res.status_code, res.json()) == (200, {"data": {"gaps": []}})
    assert find.await_args is not None
    assert find.await_args.args[1:] == (books.company_id, "yearly", 2026, 1)
    assert find.await_args.kwargs == {"fiscal_period_id": "fp-1"}

  async def test_starts_each_row_on_the_supplier_type_read_from_its_seller_country(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, rc_basis_gaps, "find_rc_basis_gaps", [{"entryId": "entry-us"}, {"entryId": "entry-unknown"}])
    non_eu = {"supplierType": "non_eu_business", "country": "US", "source": "directory"}
    asked = replace(monkeypatch, rc_basis_supplier_default, "rc_basis_supplier_defaults", {"entry-us": non_eu})
    gaps = (await client.get(GAPS, params=self.PERIOD)).json()["data"]["gaps"]
    assert gaps == [{"entryId": "entry-us", "supplierDefault": non_eu}, {"entryId": "entry-unknown", "supplierDefault": None}]
    assert asked.await_args is not None
    assert asked.await_args.args[1:] == (books.company_id, ["entry-us", "entry-unknown"])

  async def test_still_lists_the_gaps_every_picker_empty_when_the_supplier_defaults_cannot_be_read(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, rc_basis_gaps, "find_rc_basis_gaps", [{"entryId": "entry-1", "rcOutputAccount": "2614"}])
    replace(monkeypatch, rc_basis_supplier_default, "rc_basis_supplier_defaults", RuntimeError("transactions read failed"))
    res = await client.get(GAPS, params=self.PERIOD)
    assert res.json() == {"data": {"gaps": [{"entryId": "entry-1", "rcOutputAccount": "2614", "supplierDefault": None}]}}

  async def test_maps_a_lib_failure_to_the_generation_failed_envelope(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, rc_basis_gaps, "find_rc_basis_gaps", RuntimeError("boom"))
    assert code(await client.get(GAPS, params=self.PERIOD)) == (500, "VAT_REPORT_GENERATION_FAILED")
