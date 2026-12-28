"""Ports of the route tests of src/app/api/reports/{ink2,ne-bilaga,kassaflodesanalys/pdf}, and the doors without a test of their own
there: kassaflodesanalys, periodisk-sammanstallning (json and csv) and sie-export. The generators behind them are stubs, or were
mocked in the TS, so they are replaced here; what the routes do with their answers is what is tested."""

import io
import zipfile
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.common.error_messages import get_error_message
from api.common.invariants.org_number import FilingIdentityError
from api.reports import filing_report_service, kassaflodesanalys_pdf, periodisk_sammanstallning, sie_export
from api.reports import service as reports
from api.tax.ink2 import engine as ink2_engine
from api.tax.ink2 import sru_generator as ink2_sru
from api.tax.ne_bilaga import engine as ne_engine
from api.tax.ne_bilaga import sru_generator as ne_sru
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

INK2 = "/reports/ink2"
NE = "/reports/ne-bilaga"
CASH_FLOW = "/reports/kassaflodesanalys"
PS = "/reports/periodisk-sammanstallning"
SIE = "/reports/sie-export"
PERIOD_ID = "11111111-1111-4111-8111-111111111111"
UNBALANCED = "Balansräkningen är inte i balans. Tillgångar: 612000 kr, Eget kapital och skulder: 672000 kr (differens: 60000 kr)."
OUTSIDE = "Konto 8470 Egen post (100,00 kr debet) hör inte till någon ruta i NE-bilagan."


def answer(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, value: Any, *, waits: bool = True) -> Any:
  outcome = {"side_effect": value} if isinstance(value, Exception) else {"return_value": value}
  made = AsyncMock(**outcome) if waits else Mock(**outcome)
  monkeypatch.setattr(module, name, made)
  return made


@pytest.fixture
def ink2(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  return answer(monkeypatch, ink2_engine, "generate_ink2_declaration", {"ink2s": {"7763": 100_000, "7670": 406_000}})


@pytest.fixture
def ne(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  return answer(monkeypatch, ne_engine, "generate_ne_declaration", {"rutor": {"R11": 480_000}, "sruBlockers": [OUTSIDE]})


class TestInk2:
  async def test_answers_401_without_a_session(self, anonymous: httpx.AsyncClient, ink2: AsyncMock) -> None:
    assert (await anonymous.get(INK2, params={"period_id": PERIOD_ID})).status_code == 401
    ink2.assert_not_awaited()

  async def test_refuses_a_missing_period_id_with_the_typed_code(self, client: httpx.AsyncClient, books: Books, ink2: AsyncMock) -> None:
    res = await client.get(INK2)
    assert (res.status_code, res.json()["error"]["code"]) == (400, "REPORT_PERIOD_REQUIRED")
    ink2.assert_not_awaited()

  async def test_returns_the_declaration_as_json_with_the_prior_years_deficit_on_7763(
    self, client: httpx.AsyncClient, books: Books, ink2: AsyncMock, ledger_leases: list[str]
  ) -> None:
    res = await client.get(INK2, params={"period_id": PERIOD_ID})
    assert (res.status_code, res.json()) == (200, {"data": {"ink2s": {"7763": 100_000, "7670": 406_000}}})
    assert ink2.await_args is not None
    assert ink2.await_args.args[1:] == (books.company_id, PERIOD_ID)
    # Only a file holds the ledger still.
    assert ledger_leases == []

  async def test_refuses_an_sru_download_whose_number_does_not_fit_the_form_with_the_way_out(
    self, client: httpx.AsyncClient, books: Books, ink2: AsyncMock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answer(monkeypatch, ink2_sru, "generate_sru_submission", FilingIdentityError(), waits=False)
    res = await client.get(INK2, params={"period_id": PERIOD_ID, "format": "sru"})
    assert (res.status_code, res.json()["error"]["code"]) == (422, "FILING_IDENTITY_REFUSED")
    assert "kontakta supporten" in res.json()["error"]["message"]

  async def test_refuses_an_sru_download_whose_form_does_not_tie_to_the_books_with_the_reason(
    self, client: httpx.AsyncClient, books: Books, ink2: AsyncMock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answer(monkeypatch, ink2_sru, "generate_sru_submission", ink2_sru.Ink2SruBlockedError([UNBALANCED]), waits=False)
    res = await client.get(INK2, params={"period_id": PERIOD_ID, "format": "sru"})
    assert (res.status_code, res.json()["error"]["code"]) == (422, "TAX_DECL_INK2_SRU_BLOCKED")
    assert "Balansräkningen är inte i balans" in res.json()["error"]["details"]["reason"]

  async def test_answers_a_generator_failure_with_the_typed_code_and_no_stack(self, client: httpx.AsyncClient, books: Books, ink2: AsyncMock) -> None:
    ink2.side_effect = RuntimeError("Fiscal period not found")
    res = await client.get(INK2, params={"period_id": PERIOD_ID})
    assert (res.status_code, res.json()["error"]["code"]) == (500, "TAX_DECL_GENERATION_FAILED")
    assert "Traceback" not in res.text

  async def test_the_sru_download_is_both_files_in_latin_1(
    self, client: httpx.AsyncClient, books: Books, ink2: AsyncMock, monkeypatch: pytest.MonkeyPatch, ledger_leases: list[str]
  ) -> None:
    answer(monkeypatch, ink2_sru, "generate_sru_submission", {"infoSru": "#NAMN Åkeri €", "blanketterSru": "#BLANKETT INK2"}, waits=False)
    answer(monkeypatch, ink2_sru, "get_zip_filename", "INK2_SRU_5566778899_2025.zip", waits=False)
    res = await client.get(INK2, params={"period_id": PERIOD_ID, "format": "sru"})
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/zip"
    assert 'filename="INK2_SRU_5566778899_2025.zip"' in res.headers["content-disposition"]
    assert res.headers["x-request-id"]
    with zipfile.ZipFile(io.BytesIO(res.content)) as archive:
      assert {name: archive.read(name) for name in archive.namelist()} == {"INFO.SRU": b"#NAMN \xc5keri ?", "BLANKETTER.SRU": b"#BLANKETT INK2"}
    assert ledger_leases == ["report_export"]


class TestNeBilaga:
  async def test_answers_a_blocked_sru_download_with_422_and_the_reason(
    self, client: httpx.AsyncClient, books: Books, ne: AsyncMock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answer(monkeypatch, ne_sru, "generate_ne_sru_submission", ne_sru.NESruBlockedError([OUTSIDE]), waits=False)
    res = await client.get(NE, params={"period_id": PERIOD_ID, "format": "sru"})
    assert (res.status_code, res.json()["error"]["code"]) == (422, "TAX_DECL_NE_SRU_BLOCKED")
    assert "Konto 8470" in res.json()["error"]["details"]["reason"]

  async def test_refuses_an_sru_download_on_a_number_that_is_no_person_with_the_way_out(
    self, client: httpx.AsyncClient, books: Books, ne: AsyncMock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answer(monkeypatch, ne_sru, "generate_ne_sru_submission", FilingIdentityError(), waits=False)
    res = await client.get(NE, params={"period_id": PERIOD_ID, "format": "sru"})
    assert (res.status_code, res.json()["error"]["code"]) == (422, "FILING_IDENTITY_REFUSED")
    assert "kontakta supporten" in res.json()["error"]["message"]

  async def test_still_returns_the_blocked_declaration_as_json(self, client: httpx.AsyncClient, books: Books, ne: AsyncMock) -> None:
    res = await client.get(NE, params={"period_id": PERIOD_ID})
    assert res.status_code == 200
    assert res.json()["data"]["sruBlockers"] == [OUTSIDE]


class TestKassaflodesanalys:
  @pytest.fixture
  def cash_flow(self, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    answer(monkeypatch, kassaflodesanalys_pdf, "render_kassaflodesanalys_pdf", b"%PDF-1.4 test")
    return answer(monkeypatch, reports, "generate_kassaflodesanalys_with_statement", {"period_start": "2025-01-01", "total_cash_flow": 43_000})

  @pytest.mark.parametrize("url", [CASH_FLOW, f"{CASH_FLOW}/pdf"])
  async def test_answers_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, cash_flow: AsyncMock, url: str) -> None:
    assert (await anonymous.get(url, params={"period_id": PERIOD_ID})).status_code == 401
    cash_flow.assert_not_awaited()

  @pytest.mark.parametrize("url", [CASH_FLOW, f"{CASH_FLOW}/pdf"])
  async def test_answers_400_without_a_period_id(self, client: httpx.AsyncClient, books: Books, cash_flow: AsyncMock, url: str) -> None:
    assert (await client.get(url)).status_code == 400
    cash_flow.assert_not_awaited()

  async def test_answers_the_statement_beside_last_years(self, client: httpx.AsyncClient, books: Books, cash_flow: AsyncMock) -> None:
    res = await client.get(CASH_FLOW, params={"period_id": PERIOD_ID})
    assert (res.status_code, res.json()["data"]["total_cash_flow"]) == (200, 43_000)
    assert cash_flow.await_args is not None
    assert cash_flow.await_args.kwargs == {"include_previous_year": True}

  async def test_renders_nothing_for_a_period_that_cannot_be_read(self, client: httpx.AsyncClient, books: Books, cash_flow: AsyncMock) -> None:
    assert (await client.get(f"{CASH_FLOW}/pdf", params={"period_id": "missing"})).status_code == 400
    cash_flow.assert_not_awaited()

  async def test_answers_404_without_company_settings(self, client: httpx.AsyncClient, books: Books, cash_flow: AsyncMock) -> None:
    await books.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": books.company_id})
    assert (await client.get(f"{CASH_FLOW}/pdf", params={"period_id": str(books.period_id)})).status_code == 404
    cash_flow.assert_not_awaited()

  async def test_names_the_file_the_way_the_client_saves_it(
    self, client: httpx.AsyncClient, books: Books, cash_flow: AsyncMock, ledger_leases: list[str]
  ) -> None:
    res = await client.get(f"{CASH_FLOW}/pdf", params={"period_id": str(books.period_id)})
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/pdf"
    assert res.headers["content-disposition"] == (
      "attachment; filename=\"kassaflodesanalys-2025-01-01.pdf\"; filename*=UTF-8''kassaflodesanalys-2025-01-01.pdf"
    )
    assert cash_flow.await_args is not None
    assert cash_flow.await_args.args[1:] == (books.company_id, str(books.period_id))
    assert cash_flow.await_args.kwargs == {"include_previous_year": True}
    assert ledger_leases == ["report_export"]

  @pytest.mark.parametrize("url", [CASH_FLOW, f"{CASH_FLOW}/pdf"])
  async def test_answers_500_when_the_generator_fails(self, client: httpx.AsyncClient, books: Books, cash_flow: AsyncMock, url: str) -> None:
    cash_flow.side_effect = RuntimeError("Fiscal period not found")
    assert (await client.get(url, params={"period_id": str(books.period_id)})).status_code == 500

  async def test_answers_failures_with_a_body_the_download_toast_can_show(self, client: httpx.AsyncClient, books: Books, cash_flow: AsyncMock) -> None:
    unreadable = await client.get(f"{CASH_FLOW}/pdf", params={"period_id": "missing"})
    assert "Räkenskapsperioden kunde inte läsas" in str(get_error_message(unreadable.json(), status_code=400))
    await books.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": books.company_id})
    no_settings = await client.get(f"{CASH_FLOW}/pdf", params={"period_id": str(books.period_id)})
    assert get_error_message(no_settings.json(), status_code=404) == "Företagsinställningar saknas"


class TestPeriodiskSammanstallning:
  @pytest.mark.parametrize("url", [PS, f"{PS}/csv"])
  async def test_answers_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, url: str) -> None:
    assert (await anonymous.get(url)).status_code == 401

  @pytest.mark.parametrize(
    ("params", "code", "details"),
    [
      ({"periodType": "monthly", "year": "2026"}, "PS_REPORT_MISSING_PARAMS", None),
      ({"periodType": "yearly", "year": "2026", "period": "1"}, "PS_REPORT_INVALID_PERIOD_TYPE", {"received": "yearly"}),
      ({"periodType": "monthly", "year": "1999", "period": "1"}, "PS_REPORT_INVALID_YEAR", {"received": "1999"}),
      ({"periodType": "monthly", "year": "2026", "period": "x"}, "PS_REPORT_INVALID_PERIOD", {"received": "x"}),
      (
        {"periodType": "monthly", "year": "2026", "period": "13"},
        "PS_REPORT_INVALID_PERIOD",
        {"periodType": "monthly", "received": 13, "allowed": "1-12"},
      ),
      (
        {"periodType": "quarterly", "year": "2026", "period": "5"},
        "PS_REPORT_INVALID_PERIOD",
        {"periodType": "quarterly", "received": 5, "allowed": "1-4"},
      ),
    ],
  )
  async def test_refuses_a_period_it_cannot_use(
    self, client: httpx.AsyncClient, books: Books, params: dict[str, str], code: str, details: dict[str, Any] | None
  ) -> None:
    res = await client.get(PS, params=params)
    assert (res.status_code, res.json()["error"]["code"], res.json()["error"].get("details")) == (400, code, details)
    file = (await client.get(f"{PS}/csv", params=params)).json()["error"]
    assert (file["code"], file.get("details")) == (code, details if code == "PS_REPORT_INVALID_PERIOD_TYPE" else None)

  async def test_answers_the_report_reconciled_with_the_momsdeklaration(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    generate = answer(monkeypatch, periodisk_sammanstallning, "generate_periodisk_sammanstallning", {"rows": []})
    reconcile = answer(monkeypatch, periodisk_sammanstallning, "reconcile_ps_against_vat_declaration", {"rows": [], "reconciled": True})
    res = await client.get(PS, params={"periodType": "quarterly", "year": "2026", "period": "4"})
    assert (res.status_code, res.json()) == (200, {"data": {"rows": [], "reconciled": True}})
    assert generate.await_args.args[1:] == (books.company_id, "quarterly", 2026, 4)
    assert reconcile.await_args.args[1:] == (books.company_id, {"rows": []})
    generate.side_effect = RuntimeError("boom")
    res = await client.get(PS, params={"periodType": "quarterly", "year": "2026", "period": "4"})
    assert (res.status_code, res.json()["error"]["code"]) == (500, "PS_REPORT_GENERATION_FAILED")

  async def test_hands_out_the_file_or_its_refusal(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch, ledger_leases: list[str]
  ) -> None:
    params = {"periodType": "monthly", "year": "2026", "period": "3"}
    made = {"filename": "SKV574008_202603.csv", "contentType": "text/csv; charset=iso-8859-1", "bytes": b"SKV574008;\r\n"}
    file = answer(monkeypatch, filing_report_service, "get_periodisk_sammanstallning_csv", OperationOutcome(ok=True, data=made))
    res = await client.get(f"{PS}/csv", params=params)
    assert (res.status_code, res.content, res.headers["content-type"]) == (200, made["bytes"], made["contentType"])
    assert 'filename="SKV574008_202603.csv"' in res.headers["content-disposition"]
    assert res.headers["x-request-id"]
    assert file.await_args.args[1] == {"period_type": "monthly", "year": 2026, "period": 3}
    assert ledger_leases == ["report_export"]
    file.return_value = OperationOutcome(ok=False, code="PS_REPORT_MISSING_FILER_INFO")
    res = await client.get(f"{PS}/csv", params=params)
    assert (res.status_code, res.json()["error"]["code"]) == (400, "PS_REPORT_MISSING_FILER_INFO")


class TestSieExport:
  @pytest.fixture
  def export(self, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    answer(monkeypatch, sie_export, "encode_sie_to_cp437", b"#FNAMN \x8fkeri", waits=False)
    return answer(monkeypatch, sie_export, "generate_sie_export", "#FNAMN Åkeri")

  async def test_answers_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, export: AsyncMock) -> None:
    assert (await anonymous.get(SIE, params={"period_id": PERIOD_ID})).status_code == 401
    export.assert_not_awaited()

  async def test_refuses_a_missing_period_and_missing_settings(self, client: httpx.AsyncClient, books: Books, export: AsyncMock) -> None:
    res = await client.get(SIE)
    assert (res.status_code, res.json()["error"]["code"]) == (400, "REPORT_PERIOD_REQUIRED")
    await books.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": books.company_id})
    res = await client.get(SIE, params={"period_id": PERIOD_ID})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "SIE_EXPORT_COMPANY_NOT_FOUND")
    export.assert_not_awaited()

  @pytest.mark.parametrize(
    ("params", "body", "content_type", "excluded"),
    [
      ({}, "#FNAMN Åkeri".encode(), "text/plain; charset=utf-8", False),
      ({"encoding": "cp437", "exclude_closing": "true"}, b"#FNAMN \x8fkeri", "application/octet-stream", True),
    ],
  )
  async def test_exports_the_period_in_the_encoding_asked_for(
    self, client: httpx.AsyncClient, books: Books, export: AsyncMock, params: dict[str, str], body: bytes, content_type: str, excluded: bool
  ) -> None:
    res = await client.get(SIE, params={"period_id": PERIOD_ID, **params})
    assert (res.status_code, res.content, res.headers["content-type"]) == (200, body, content_type)
    assert f'filename="export_{PERIOD_ID}.se"' in res.headers["content-disposition"]
    assert res.headers["x-request-id"]
    assert export.await_args is not None
    assert export.await_args.args[2] == {
      "fiscal_period_id": PERIOD_ID,
      "company_name": "Testbolaget AB",
      "org_number": "5566778899",
      "exclude_year_end_closing": excluded,
    }

  async def test_answers_500_with_the_typed_code_when_the_export_fails(self, client: httpx.AsyncClient, books: Books, export: AsyncMock) -> None:
    export.side_effect = RuntimeError("boom")
    res = await client.get(SIE, params={"period_id": str(uuid4())})
    assert (res.status_code, res.json()["error"]["code"]) == (500, "SIE_EXPORT_FAILED")
