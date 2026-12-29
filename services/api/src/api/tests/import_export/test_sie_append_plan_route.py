"""POST /import/sie/append-plan: the wizard's "Lägg till nya verifikat" preview (issue #108) (port of
src/app/api/import/sie/append-plan/__tests__/route.test.ts, 6 cases). The planner is faked, as there; its own cases are
import_export.api.20's."""

import json
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.sie import append
from api.sie.append import SIEAppendPlan, SIEAppendRefusal
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.import_export.arcim import Fake, Fakes
from api.tests.parties.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/import/sie/append-plan"
SIE = "\n".join(
  [
    "#FLAGGA 0",
    '#PROGRAM "Fortnox" "3.0"',
    "#SIETYP 4",
    "#RAR 0 20260101 20261231",
    '#KONTO 1930 "Bank"',
    '#KONTO 3001 "Försäljning"',
    '#VER A 7 20261215 "Faktura 7"',
    "{",
    "#TRANS 1930 {} 100.00",
    "#TRANS 3001 {} -100.00",
    "}",
  ]
)
MAPPINGS = [
  {
    "sourceAccount": number,
    "sourceName": "Konto",
    "targetAccount": number,
    "targetName": "Konto",
    "confidence": 1,
    "matchType": "exact",
    "isOverride": False,
  }
  for number in ("1930", "3001")
]
COUNTS = {"total": 1, "present": 0, "conflicts": 0, "possibleDuplicates": 0, "new": 1, "toAdd": 1}
PLAN = SIEAppendPlan(
  fiscal_period_id="period-2026",
  base_import_id="base-import",
  refusal=None,
  fiscal_year={"start": "2026-01-01", "end": "2026-12-31"},
  counts=COUNTS,
  year_series=["A"],
)
PLAN_JSON = {
  "fiscalPeriodId": "period-2026",
  "baseImportId": "base-import",
  "fiscalYear": {"start": "2026-01-01", "end": "2026-12-31"},
  "counts": COUNTS,
  "vouchers": [],
  "vouchersTruncated": False,
  "series": [],
  "yearSeries": ["A"],
  "warnings": [],
  "refusal": None,
}


@pytest.fixture
def planner(monkeypatch: pytest.MonkeyPatch) -> Fake:
  return Fakes(monkeypatch).patch(append, "plan_sie_append", PLAN)


async def plan(client: httpx.AsyncClient, content: str | None = SIE, name: str = "append.se", **fields: str) -> httpx.Response:
  return await client.post(URL, data=fields or {"x": "y"}, files={"file": (name, content.encode())} if content is not None else {})


def code(response: httpx.Response) -> tuple[int, str]:
  return response.status_code, response.json()["error"]["code"]


async def test_answers_401_when_unauthenticated(app: FastAPI, company: UUID, planner: Fake) -> None:
  assert (await anonymous(app, "POST", URL, files={"file": ("append.se", SIE.encode())})).status_code == 401
  assert planner.calls == []


async def test_refuses_a_request_without_an_sie_file(client: httpx.AsyncClient, company: UUID) -> None:
  assert code(await plan(client, None)) == (400, "SIE_PARSE_NO_FILE")
  assert code(await plan(client, name="append.txt")) == (400, "SIE_PARSE_INVALID_TYPE")


@pytest.mark.parametrize(
  "fields", [{"options": json.dumps({"seriesMap": {"K": ""}})}, {"options": "{"}, {"mappings": "{"}, {"mappings": json.dumps([{"sourceAccount": "1930"}])}]
)
async def test_refuses_options_and_mappings_it_cannot_use(client: httpx.AsyncClient, company: UUID, planner: Fake, fields: dict[str, str]) -> None:
  assert code(await plan(client, **fields)) == (400, "VALIDATION_ERROR")
  assert planner.calls == []


async def test_answers_404_when_the_uploaded_file_is_gone_from_storage(client: httpx.AsyncClient, company: UUID, planner: Fake) -> None:
  path = f"{company}/sie-intake/0b6f2d4e-8a51-4c3e-9f1a-2a7d6c5b4e3f.se"
  response = await plan(client, None, storagePath=path, filename="append.se")
  assert code(response) == (404, "NOT_FOUND")
  error = response.json()["error"]
  assert (error["message"], error["message_en"], error["details"]) == (
    "Den uppladdade SIE-filen hittades inte. Ladda upp filen igen.",
    "The uploaded SIE file was not found. Upload the file again.",
    {"field": "storagePath"},
  )
  foreign = await plan(client, None, storagePath=path.replace(str(company), str(uuid4())), filename="append.se")
  assert code(foreign) == (400, "VALIDATION_ERROR")
  assert planner.calls == []


async def test_returns_the_plan_for_the_file_the_given_mappings_and_options(client: httpx.AsyncClient, company: UUID, planner: Fake) -> None:
  # The series for a voucher without one reaches the plan as it reaches the job (crm#1751).
  options = {"includePossibleDuplicates": True, "voucherSeries": "N", "seriesMap": {"K": "A"}}
  response = await plan(client, mappings=json.dumps(MAPPINGS), options=json.dumps({**options, "importTransactions": False}))
  assert response.status_code == 200
  assert response.json()["data"] == PLAN_JSON
  [(company_id, parsed, mappings, sent)] = planner.args
  assert (company_id, len(parsed["vouchers"])) == (company, 1)
  assert [mapping["targetAccount"] for mapping in mappings] == ["1930", "3001"]
  assert sent == options


async def test_suggests_the_mappings_the_import_would_use_when_none_are_sent(client: httpx.AsyncClient, company: UUID, planner: Fake) -> None:
  assert (await plan(client)).status_code == 200
  [(_company, _parsed, mappings, options)] = planner.args
  assert [(mapping["sourceAccount"], mapping["targetAccount"]) for mapping in mappings] == [("1930", "1930"), ("3001", "3001")]
  assert options == {}


async def test_answers_the_plans_refusal(client: httpx.AsyncClient, company: UUID, planner: Fake) -> None:
  planner.answer = SIEAppendPlan(None, None, SIEAppendRefusal("SIE_IMPORT_APPEND_NO_BASE", "Året är inte importerat.", {"year": 2026}))
  refusal = (await plan(client)).json()["data"]["refusal"]
  assert refusal == {"code": "SIE_IMPORT_APPEND_NO_BASE", "message": "Året är inte importerat.", "details": {"year": 2026}}


async def test_takes_the_year_of_a_file_without_one_from_the_books(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, planner: Fake
) -> None:
  without_year = SIE.replace("#RAR 0 20260101 20261231\n", "")
  assert code(await plan(client, without_year)) == (400, "VALIDATION_ERROR")
  assert planner.calls == []
  await insert_fiscal_period(session, user.id, company, period_start=date(2026, 1, 1), period_end=date(2026, 12, 31), name="2026")
  assert (await plan(client, without_year)).status_code == 200
  parsed: dict[str, Any] = planner.args[0][1]
  assert (parsed["stats"]["fiscalYearStart"], parsed["stats"]["fiscalYearEnd"]) == ("2026-01-01", "2026-12-31")
