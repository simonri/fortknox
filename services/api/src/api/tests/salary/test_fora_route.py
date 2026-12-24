"""Port of src/app/api/salary/fora/__tests__/route.test.ts (6 cases). As in the TS, the report service is mocked (it is
part 2 of salary.api.11, with its own suite)."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.salary.fora import monthly_report
from api.tests.salary.conftest import anonymous
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

URL = "/salary/fora"
KALLE = {"employeeId": "195408012230", "firstName": "Kalle", "lastName": "Hall"}
REPORT = {
  "year": 2026,
  "month": 10,
  "filename": "Fora_5565601712_202610.json",
  "file": {
    "source": "Accounted",
    "reports": [
      {
        "refId": "202610",
        "organizationNumber": "5565601712",
        "employments": [{**KALLE, "employmentEndDate": None, "markups": [{"fokId": "FOK306834", "startDate": "20240101"}]}],
        "payrolls": [{**KALLE, "payMonth": "202610", "payAmount": 31250.0}],
      }
    ],
  },
  "payrolls": [
    {
      "employee_id": "emp-1",
      "employee_name": "Kalle Hall",
      "personnummer_masked": "19540801-XXXX",
      "fok_id": "FOK306834",
      "pay_amount": 31250,
      "employment_end": None,
    }
  ],
  "total_pay_amount": 31250,
  "salary_run_ids": ["run-1"],
  "warnings": [],
}


@pytest.fixture
def generate(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  state: dict[str, Any] = {"calls": [], "result": None}

  async def fake(session: Any, **kwargs: Any) -> Any:
    state["calls"].append(kwargs)
    return state["result"]

  monkeypatch.setattr(monthly_report, "generate_fora_monthly_report", fake)
  return state


async def test_returns_401_when_not_authenticated(app: FastAPI, generate: dict[str, Any]) -> None:
  assert (await anonymous(app, "GET", f"{URL}?year=2026&month=10")).status_code == 401
  assert generate["calls"] == []


@pytest.mark.parametrize("query", ["", "?year=2026", "?year=2026&month=13", "?year=abc&month=10", "?year=2026&month=10&download=yes"])
async def test_returns_400_for_the_query(client: httpx.AsyncClient, company: UUID, generate: dict[str, Any], query: str) -> None:
  assert (await client.get(URL + query)).status_code == 400
  assert generate["calls"] == []


async def test_answers_the_summary_without_the_file(client: httpx.AsyncClient, company: UUID, generate: dict[str, Any]) -> None:
  generate["result"] = {"ok": True, "data": REPORT}
  response = await client.get(f"{URL}?year=2026&month=10")
  assert response.status_code == 200
  assert [(str(c["company_id"]), c["year"], c["month"]) for c in generate["calls"]] == [(str(company), 2026, 10)]
  assert response.json()["data"] == {**{k: v for k, v in REPORT.items() if k != "file"}, "employee_count": 1}
  # No full personnummer.
  assert "195408012230" not in response.text


async def test_downloads_the_json_file_with_download_1(client: httpx.AsyncClient, company: UUID, generate: dict[str, Any]) -> None:
  generate["result"] = {"ok": True, "data": REPORT}
  response = await client.get(f"{URL}?year=2026&month=10&download=1")
  assert response.status_code == 200
  assert response.headers["content-type"] == "application/json; charset=utf-8"
  assert "Fora_5565601712_202610.json" in response.headers["content-disposition"]
  assert response.json() == REPORT["file"]
  # JSON.stringify(file, null, 2): two spaces, a whole amount without decimals.
  assert response.text.startswith('{\n  "source": "Accounted",\n  "reports": [\n    {\n      "refId": "202610",')
  assert '"payAmount": 31250\n' in response.text


async def test_returns_400_incomplete_with_the_issues(client: httpx.AsyncClient, company: UUID, generate: dict[str, Any]) -> None:
  issues = [{"code": "FORA_NO_CODED_EMPLOYEES", "message": "Ingen anställd har en Fora-kod."}]
  generate["result"] = {"ok": False, "code": "FORA_REPORT_INCOMPLETE", "issues": issues}
  response = await client.get(f"{URL}?year=2026&month=10")
  assert response.status_code == 400
  assert response.json()["error"]["code"] == "FORA_REPORT_INCOMPLETE"
  assert response.json()["error"]["details"]["issues"] == issues


async def test_returns_404_when_the_company_is_gone_and_500_on_a_database_error(client: httpx.AsyncClient, company: UUID, generate: dict[str, Any]) -> None:
  generate["result"] = {"ok": False, "code": "COMPANY_NOT_FOUND"}
  assert (await client.get(f"{URL}?year=2026&month=10")).status_code == 404
  generate["result"] = {"ok": False, "code": "DB_ERROR", "cause": {"message": "boom"}}
  assert (await client.get(f"{URL}?year=2026&month=10")).status_code == 500
