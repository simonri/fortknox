"""Ports of src/app/api/reports/ink3/__tests__/route.test.ts and of the PDF and inputs service cases of
src/lib/reports/ink3/__tests__/generate.test.ts, over real rows where the TS mocked the services."""

import json
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.reports import filing_report_service, trial_balance
from api.reports.ink3.inputs import load_ink3_inputs
from api.tests.reports.conftest import Books, pdf_text
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

UNDERLAG = "/reports/ink3"
INPUTS = "/reports/ink3/inputs"
STRANGE_PERIOD = "11111111-1111-4111-8111-111111111111"
BODY: dict[str, Any] = {"allmannyttig": True, "account_treatments": {"3010": "taxable"}, "field_overrides": {"8671": 1_000}}
SAVED = {"allmannyttig": True, "accountTreatments": {"3010": "taxable"}, "fieldOverrides": {"8671": 1_000}}


async def become(books: Books, form: str) -> None:
  await books.settings(company_name="Föreningen", org_number="802400-0000", entity_type=form)
  await books.session.execute(text("UPDATE companies SET entity_type = :f WHERE id = :c"), {"f": form, "c": books.company_id})


@pytest_asyncio.fixture
async def forening(books: Books) -> Books:
  await become(books, "ideell_forening")
  await books.verifikat("2026-04-01", ("1930", 15_000, 0), ("3901", 0, 15_000))
  await books.verifikat("2026-05-01", ("1930", 5_000, 0), ("3010", 0, 5_000))
  await books.verifikat("2026-06-01", ("5010", 10_000, 0), ("1930", 0, 10_000))
  return books


async def ending_mid_year(books: Books) -> str:
  await books.session.execute(text("DELETE FROM fiscal_periods WHERE id = :id"), {"id": books.period_id})
  return await books.insert("fiscal_periods", name="Brutet år", period_start="2025-07-01", period_end="2026-06-30")


def asked(books: Books, **params: str) -> dict[str, str]:
  return {"period_id": str(books.period_id), **params}


@pytest.mark.parametrize(("method", "path"), [("GET", UNDERLAG), ("GET", INPUTS), ("PUT", INPUTS)])
async def test_401_without_a_session(anonymous: httpx.AsyncClient, method: str, path: str) -> None:
  assert (await anonymous.request(method, path, params={"period_id": STRANGE_PERIOD})).status_code == 401


class TestUnderlag:
  @pytest.mark.parametrize("params", [{}, {"period_id": "not-a-uuid"}, {"period_id": STRANGE_PERIOD, "format": "sru"}])
  async def test_400s_the_query(self, client: httpx.AsyncClient, params: dict[str, str]) -> None:
    assert (await client.get(UNDERLAG, params=params)).status_code == 400

  async def test_answers_each_refusal_with_its_status(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(period: str) -> tuple[int, str]:
      res = await client.get(UNDERLAG, params={"period_id": period})
      return res.status_code, res.json()["error"]["code"]

    assert await refused(STRANGE_PERIOD) == (404, "FISCAL_PERIOD_NOT_FOUND")
    await become(books, "aktiebolag")
    assert await refused(books.period_id) == (400, "TAX_DECL_INK3_WRONG_LEGAL_FORM")
    await become(books, "ideell_forening")
    period = await ending_mid_year(books)
    assert await refused(period) == (422, "TAX_DECL_INK3_PERIOD_NOT_SUPPORTED")
    monkeypatch.setattr(filing_report_service, "get_ink3_underlag", AsyncMock(return_value=OperationOutcome(ok=False, code="TAX_DECL_GENERATION_FAILED")))
    assert await refused(period) == (500, "TAX_DECL_GENERATION_FAILED")

  async def test_returns_the_underlag_as_json(self, client: httpx.AsyncClient, forening: Books) -> None:
    res = await client.get(UNDERLAG, params=asked(forening))
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["fiscalYear"]["id"] == str(forening.period_id)
    assert data["filing"]["8650"] == 15_000

  async def test_returns_the_pdf(self, client: httpx.AsyncClient, forening: Books) -> None:
    inputs = {**BODY, "account_treatments": {"3010": "taxable", "5010": "shared"}, "field_overrides": {"8822": True, "8620": "Kulturarv"}}
    assert (await client.put(INPUTS, params=asked(forening), json=inputs)).status_code == 200
    res = await client.get(UNDERLAG, params=asked(forening, format="pdf"))
    assert res.status_code == 200, res.text
    assert res.headers["content-type"] == "application/pdf"
    assert "ink3-underlag-2026-01-01--2026-12-31.pdf" in res.headers["content-disposition"]
    assert res.headers["x-request-id"]
    printed = pdf_text(res)
    for expected in (
      "Inkomstdeklaration 3, underlag",
      "Räkenskapsår 2026-01-01 till 2026-12-31",
      "Beskattningsperiod 2026P4 · Fältkoder enligt INK3R_SKV2003-33-02-26-07.xls",
      "Org.nr: 802400-0000",
      "Detta är inte en inlämnad deklaration",
      "Allmännyttig enligt föreningens egen bedömning: ja.",
      "rutor markerade med * väntar på föreningens bedömning.",
      "Som ska tas upp/dras av",
      "8673",
      "15 000",
      "INK3SUF Särskild uppgift: ändamål",
      "Kulturarv",
      "Sida 1 av",
    ):
      assert expected in printed

  async def test_the_pdf_leaves_out_ink3suf_until_the_forening_is_stated_allmannyttig(self, client: httpx.AsyncClient, forening: Books) -> None:
    printed = pdf_text(await client.get(UNDERLAG, params=asked(forening, format="pdf")))
    assert "egen bedömning: inte angivet." in printed
    assert "INK3S Skattemässiga justeringar" in printed
    assert "INK3SUF Särskild" not in printed

  async def test_only_the_pdf_waits_for_a_complete_ledger(
    self, client: httpx.AsyncClient, forening: Books, ledger_leases: Any, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(trial_balance, "generate_trial_balance", AsyncMock(return_value={"rows": []}))
    await client.get(UNDERLAG, params=asked(forening))
    assert not ledger_leases
    await client.get(UNDERLAG, params=asked(forening, format="pdf"))
    assert ledger_leases


class TestGetInputs:
  async def test_400s_a_missing_period_id(self, client: httpx.AsyncClient) -> None:
    assert (await client.get(INPUTS)).status_code == 400

  async def test_404s_a_period_that_is_not_the_companys(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.get(INPUTS, params={"period_id": STRANGE_PERIOD})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "FISCAL_PERIOD_NOT_FOUND")

  async def test_returns_the_saved_inputs_whatever_the_form(self, client: httpx.AsyncClient, books: Books) -> None:
    empty = await client.get(INPUTS, params=asked(books))
    assert (empty.status_code, empty.json()["data"]) == (200, {"allmannyttig": None, "accountTreatments": {}, "fieldOverrides": {}})
    await books.insert("ink3_underlag_inputs", fiscal_period_id=books.period_id, **BODY, updated_by=books.user_id)
    assert (await client.get(INPUTS, params=asked(books))).json()["data"] == SAVED


class TestPutInputs:
  async def test_403_for_a_viewer(self, client: httpx.AsyncClient, forening: Books) -> None:
    await forening.role("viewer")
    assert (await client.put(INPUTS, params=asked(forening), json=BODY)).status_code == 403
    # Refused before the body is read.
    assert (await client.put(INPUTS, params=asked(forening), json={})).status_code == 403

  @pytest.mark.parametrize(
    "body",
    [
      pytest.param({**BODY, "account_treatments": {"1930": "taxable"}}, id="a balance sheet account"),
      pytest.param({**BODY, "account_treatments": {"3010": "partly"}}, id="an unknown treatment"),
      pytest.param({**BODY, "field_overrides": {"8671": 10.5}}, id="ore in an override"),
      pytest.param({"account_treatments": {}, "field_overrides": {}}, id="a missing allmannyttig"),
      pytest.param({**BODY, "extra": 1}, id="an extra key"),
    ],
  )
  async def test_400s(self, client: httpx.AsyncClient, forening: Books, body: dict[str, Any]) -> None:
    assert (await client.put(INPUTS, params=asked(forening), json=body)).status_code == 400

  @pytest.mark.parametrize("number", ["1e999", "-1e999", "1" + "0" * 400])
  async def test_400s_an_override_that_overflows_to_infinity(self, client: httpx.AsyncClient, forening: Books, number: str) -> None:
    raw = f'{{"allmannyttig":true,"account_treatments":{{}},"field_overrides":{{"8671":{number}}}}}'
    res = await client.put(INPUTS, params=asked(forening), content=raw, headers={"content-type": "application/json"})
    assert res.status_code == 400, res.text

  async def test_400s_a_missing_period_id(self, client: httpx.AsyncClient) -> None:
    assert (await client.put(INPUTS, json=BODY)).status_code == 400

  async def test_answers_each_refusal_with_its_status_and_saves_nothing(self, client: httpx.AsyncClient, books: Books) -> None:
    async def refused(period: str, body: dict[str, Any] = BODY) -> tuple[int, dict[str, Any]]:
      res = await client.put(INPUTS, params={"period_id": period}, json=body)
      return res.status_code, res.json()["error"]

    status, error = await refused(STRANGE_PERIOD)
    assert (status, error["code"]) == (404, "FISCAL_PERIOD_NOT_FOUND")
    await become(books, "aktiebolag")
    status, error = await refused(books.period_id)
    assert (status, error["code"]) == (400, "TAX_DECL_INK3_WRONG_LEGAL_FORM")
    await become(books, "ideell_forening")
    overrides = {"8695": 5, "8688": -1, "8822": 3, "9999": 1, "8040": True, "8041": True}
    status, error = await refused(books.period_id, {**BODY, "field_overrides": overrides})
    assert (status, error["code"]) == (400, "VALIDATION_ERROR")
    assert "Fältkod 8695 är en summa och räknas fram ur de andra rutorna." in error["message"]
    assert "Fältkod 8040 och 8041 kan inte båda vara ikryssade." in error["message"]
    assert [issue["code"] for issue in error["details"]["issues"]] == ["8688", "8695", "8822", "9999", "8041"]
    mid_year = await ending_mid_year(books)
    status, error = await refused(mid_year)
    assert (status, error["code"]) == (422, "TAX_DECL_INK3_PERIOD_NOT_SUPPORTED")
    assert error["details"] == {"beskattningsperiod": "2026P2", "supported": ["2026P4", "2027P1", "2027P2", "2027P3"]}
    assert "beskattningsperiod 2026P4" in error["message"]
    assert (await load_ink3_inputs(books.session, books.company_id, mid_year))["allmannyttig"] is None

  async def test_saves_in_the_callers_name_replacing_the_periods_one_row(self, client: httpx.AsyncClient, forening: Books) -> None:
    first = await client.put(INPUTS, params=asked(forening), json={"allmannyttig": None, "account_treatments": {}, "field_overrides": {"8040": True}})
    assert first.status_code == 200, first.text
    res = await client.put(INPUTS, params=asked(forening), json=BODY)
    assert (res.status_code, res.json()["data"]) == (200, SAVED)
    rows = (await forening.session.execute(text("SELECT * FROM ink3_underlag_inputs WHERE company_id = :c"), {"c": forening.company_id})).mappings()
    (row,) = rows
    assert (str(row["fiscal_period_id"]), str(row["updated_by"])) == (str(forening.period_id), str(forening.user_id))
    assert (row["account_treatments"], json.dumps(row["field_overrides"])) == ({"3010": "taxable"}, '{"8671": 1000}')
