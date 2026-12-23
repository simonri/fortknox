"""Ports of the NE-bilaga route tests of bookkeeping.api.13:

- src/app/api/bookkeeping/fiscal-periods/[id]/ef-declaration/__tests__/route.test.ts (17 with its it.each)
- src/app/api/bookkeeping/fiscal-periods/[id]/ef-declaration/inputs/__tests__/route.test.ts (14 with its it.each)

The computation and the stored inputs are the closing module's and stubbed here; the TS mocked the same functions. The
period and the posted entry count are read from Postgres."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.closing import ne_declaration_inputs as owner
from api.closing.ne_declaration_inputs import EfDeclarationNotApplicableError
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous, answers, error_code, insert_period
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_posted_journal_entry
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PREVIEW = {"bookedSurplus": 130_000, "items": [{"kind": "egenavgifter", "amount": 32_500, "ne_ruta": "R43"}], "rutor": {"R12": 130_000}, "warnings": []}
COMPUTE = "compute_ef_declaration_preview"


@pytest_asyncio.fixture
async def period(session: AsyncSession, user: User, company: UUID) -> UUID:
  return await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", name="2025")


def url(period_id: Any, tail: str = "") -> str:
  return f"/bookkeeping/fiscal-periods/{period_id}/ef-declaration{tail}"


class TestPreview:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    computed = answers(monkeypatch, owner, COMPUTE, PREVIEW)
    assert (await anonymous(app, "GET", url(uuid4()))).status_code == 401
    assert computed == []

  @pytest.mark.parametrize(
    "query",
    [
      pytest.param("?kapitalunderlag=abc", id="a non-numeric amount"),
      pytest.param("?category=retired", id="an unknown egenavgifter category"),
      pytest.param("?priorYearSchablonavdrag=-100", id="a negative prior-year amount"),
      pytest.param("?sparatFordelningsbelopp=-1", id="a negative sparat fördelningsbelopp"),
      pytest.param("?pfondExistingFonder=2019-50000", id="earlier funds not written as år:belopp"),
      pytest.param("?pfondExistingFonder=2019:1000,2019:2000", id="the same avsättningsår twice"),
    ],
  )
  async def test_returns_400_for(self, client: httpx.AsyncClient, period: UUID, monkeypatch: pytest.MonkeyPatch, query: str) -> None:
    computed = answers(monkeypatch, owner, COMPUTE, PREVIEW)
    assert (await client.get(url(period, query))).status_code == 400
    assert computed == []

  async def test_returns_404_for_a_period_that_is_not_the_active_companys(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch, other_company_period: UUID
  ) -> None:
    computed = answers(monkeypatch, owner, COMPUTE, PREVIEW)
    res = await client.get(url(other_company_period))
    assert res.status_code == 404
    assert error_code(res) == "FISCAL_PERIOD_NOT_FOUND"
    assert computed == []

  async def test_refuses_an_aktiebolag(self, client: httpx.AsyncClient, period: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, owner, COMPUTE, EfDeclarationNotApplicableError("aktiebolag"))
    res = await client.get(url(period, "?category=full"))
    assert res.status_code == 400
    assert error_code(res) == "EF_DECLARATION_WRONG_LEGAL_FORM"

  async def test_returns_the_preview_with_the_posted_entry_count_and_parsed_inputs(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, period: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    seeded = Seeded(user.id, company, period)
    for number in (1, 2):
      await insert_posted_journal_entry(session, seeded, voucher_number=number, entry_date=date(2025, 6, number))
    await insert_draft_journal_entry(session, seeded, entry_date=date(2025, 6, 3))
    computed = answers(monkeypatch, owner, COMPUTE, PREVIEW)
    query = {
      "category": "pensioner",
      "kapitalunderlag": -600_000,
      "expansionsfondKapitalunderlag": 250_000,
      "priorYearSchablonavdrag": 12_000,
      "priorYearActualCharged": 9_000,
      "pfondDesiredAmount": 20_000,
      "expansionsfondExistingBalance": 0,
      "expansionsfondDesiredChange": -5_000,
    }
    res = await client.get(url(period), params=query)
    assert res.status_code == 200
    assert res.json()["data"] == {**PREVIEW, "postedEntryCount": 2, "inputWarnings": []}
    assert computed == [(company, str(period), query)]

  async def test_warns_when_kapitalunderlag_is_not_entered_and_reports_zero_posted_entries(
    self, client: httpx.AsyncClient, period: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers(monkeypatch, owner, COMPUTE, PREVIEW)
    data = (await client.get(url(period, "?category=full"))).json()["data"]
    assert data["postedEntryCount"] == 0
    assert data["inputWarnings"] == [
      "Kapitalunderlag saknas: räntefördelning beräknas inte. Fyll i kapitalunderlaget vid årets ingång, även om det är 0 eller negativt."
    ]

  async def test_reads_an_empty_amount_as_not_entered_not_as_0(
    self, client: httpx.AsyncClient, company: UUID, period: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    computed = answers(monkeypatch, owner, COMPUTE, PREVIEW)
    res = await client.get(url(period, "?category=full&kapitalunderlag=&pfondDesiredAmount=%20"))
    assert res.status_code == 200
    [warning] = res.json()["data"]["inputWarnings"]
    assert warning.startswith("Kapitalunderlag saknas")
    assert computed == [(company, str(period), {"category": "full"})]

  @pytest.mark.parametrize(
    ("query", "warnings"),
    [
      pytest.param(
        "?kapitalunderlag=100000&expansionsfondDesiredChange=50000",
        [
          "Kapitalunderlag för expansionsfond saknas: avsättningen begränsas till 0 kr. Fyll i kapitalunderlaget vid årets utgång."
        ],
        id="an expansionsfond avsättning without a closing kapitalunderlag",
      ),
      pytest.param("?kapitalunderlag=100000&expansionsfondDesiredChange=-50000", [], id="a återföring asks for nothing"),
      pytest.param(
        "?kapitalunderlag=100000&expansionsfondExistingBalance=80000",
        [
          "Kapitalunderlag för expansionsfond saknas: det går inte att se om expansionsfonden ryms inom 125,94 % av kapitalunderlaget. "
          "Det som överstiger måste återföras. Fyll i kapitalunderlaget vid årets utgång."
        ],
        id="an existing expansionsfond that cannot be checked",
      ),
    ],
  )
  async def test_the_expansionsfond_warnings(
    self, client: httpx.AsyncClient, period: UUID, monkeypatch: pytest.MonkeyPatch, query: str, warnings: list[str]
  ) -> None:
    answers(monkeypatch, owner, COMPUTE, PREVIEW)
    assert (await client.get(url(period, query))).json()["data"]["inputWarnings"] == warnings

  async def test_passes_the_sparat_fordelningsbelopp_on(
    self, client: httpx.AsyncClient, company: UUID, period: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    computed = answers(monkeypatch, owner, COMPUTE, PREVIEW)
    assert (await client.get(url(period, "?kapitalunderlag=110000&sparatFordelningsbelopp=10000"))).status_code == 200
    assert computed == [(company, str(period), {"kapitalunderlag": 110_000, "sparatFordelningsbelopp": 10_000})]

  async def test_passes_earlier_periodiseringsfonder_on_as_year_and_balance(
    self, client: httpx.AsyncClient, company: UUID, period: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    computed = answers(monkeypatch, owner, COMPUTE, PREVIEW)
    assert (await client.get(url(period, "?kapitalunderlag=0&pfondExistingFonder=2019:50000,2021:30000.5"))).status_code == 200
    fonder = [{"cohort_year": 2019, "balance": 50_000}, {"cohort_year": 2021, "balance": 30_000.5}]
    assert computed == [(company, str(period), {"kapitalunderlag": 0, "pfondExistingFonder": fonder})]


class TestGetInputs:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = answers(monkeypatch, owner, "load_ne_declaration_inputs")
    assert (await anonymous(app, "GET", url(uuid4(), "/inputs"))).status_code == 401
    assert loaded == []

  async def test_returns_404_for_a_period_that_is_not_the_active_companys(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, other_company_period: UUID
  ) -> None:
    loaded = answers(monkeypatch, owner, "load_ne_declaration_inputs")
    res = await client.get(url(other_company_period, "/inputs"))
    assert res.status_code == 404
    assert error_code(res) == "FISCAL_PERIOD_NOT_FOUND"
    assert loaded == []

  async def test_returns_the_saved_or_carried_inputs(self, client: httpx.AsyncClient, company: UUID, period: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    stored = {"inputs": {"priorYearSchablonavdrag": 61_250}, "source": "carried", "carriedFrom": {"fiscalPeriodId": "period-0", "name": "2024"}}
    loaded = answers(monkeypatch, owner, "load_ne_declaration_inputs", stored)
    res = await client.get(url(period, "/inputs"))
    assert res.status_code == 200
    assert res.json() == {"data": stored}
    assert loaded == [(company, str(period))]

  async def test_refuses_an_aktiebolag(self, client: httpx.AsyncClient, period: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, owner, "load_ne_declaration_inputs", EfDeclarationNotApplicableError("aktiebolag"))
    res = await client.get(url(period, "/inputs"))
    assert res.status_code == 400
    assert error_code(res) == "EF_DECLARATION_WRONG_LEGAL_FORM"


class TestPutInputs:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = answers(monkeypatch, owner, "save_ne_declaration_inputs")
    assert (await anonymous(app, "PUT", url(uuid4(), "/inputs"), json={"category": "full"})).status_code == 401
    assert saved == []

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, viewer_company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = answers(monkeypatch, owner, "save_ne_declaration_inputs")
    assert (await client.put(url(uuid4(), "/inputs"), json={"category": "full"})).status_code == 403
    assert saved == []

  @pytest.mark.parametrize(
    "body",
    [
      pytest.param({"kapital": 1}, id="an unknown key"),
      pytest.param({"category": "retired"}, id="an unknown category"),
      pytest.param({"priorYearSchablonavdrag": -1}, id="a negative prior-year amount"),
      pytest.param({"pfondExistingFonder": [{"cohort_year": 2023, "balance": 1}, {"cohort_year": 2023, "balance": 2}]}, id="the same avsättningsår twice"),
      pytest.param({"pfondExistingFonder": [{"cohort_year": 2023, "balance": 0}]}, id="a fund without a balance"),
      pytest.param({"kapitalunderlag": "100000"}, id="a number as text"),
    ],
  )
  async def test_returns_400_for(self, client: httpx.AsyncClient, period: UUID, monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]) -> None:
    saved = answers(monkeypatch, owner, "save_ne_declaration_inputs")
    assert (await client.put(url(period, "/inputs"), json=body)).status_code == 400
    assert saved == []

  async def test_returns_404_for_a_period_that_is_not_the_active_companys(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, other_company_period: UUID
  ) -> None:
    saved = answers(monkeypatch, owner, "save_ne_declaration_inputs")
    assert (await client.put(url(other_company_period, "/inputs"), json={"category": "full"})).status_code == 404
    assert saved == []

  async def test_saves_the_inputs_in_the_callers_name(
    self, client: httpx.AsyncClient, user: User, company: UUID, period: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    inputs = {"category": "full", "kapitalunderlag": 250_000, "pfondExistingFonder": [{"cohort_year": 2023, "balance": 40_000}]}
    saved = answers(monkeypatch, owner, "save_ne_declaration_inputs", {"inputs": inputs, "source": "saved"})
    res = await client.put(url(period, "/inputs"), json=inputs)
    assert res.status_code == 200
    assert res.json()["data"]["source"] == "saved"
    assert saved == [(company, str(period), user.id, inputs)]
