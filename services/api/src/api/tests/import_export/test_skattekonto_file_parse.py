"""POST /import/skattekonto-file/parse (port of src/app/api/import/skattekonto-file/parse/__tests__/route.test.ts), on real
rows."""

import re
from datetime import date
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.sie.bank_file.parser import generate_file_hash
from api.tests.import_export import skattekonto_fakes
from api.tests.parties.conftest import anonymous, insert_row
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

URL = "/import/skattekonto-file/parse"
MODERN_CSV = "\r\n".join(
  [
    '"Testbolaget AB";"556677-8899";""',
    '"";"Ingående saldo 2026-05-03";"-500"',
    '"2026-06-06";"Kostnadsränta";"-10"',
    '"2026-07-11";"Inbetalning bokförd 260710";"24 000"',
    '"";"Utgående saldo 2026-08-01";"23 490"',
  ]
)
BANK_CSV = "Bokföringsdag;Valutadag;Verifikationsnummer;Text;Belopp;Saldo\n2024-01-15;2024-01-15;12345;SPOTIFY AB;-99,00;12345,67"


@pytest.fixture(autouse=True)
def dedup(monkeypatch: pytest.MonkeyPatch) -> None:
  skattekonto_fakes.install(monkeypatch)


async def _post(client: httpx.AsyncClient, content: str, filename: str = "Kontoutdrag.csv") -> httpx.Response:
  return await client.post(URL, files={"file": (filename, content.encode(), "text/csv")})


async def _parse(client: httpx.AsyncClient, content: str = MODERN_CSV) -> dict[str, Any]:
  response = await _post(client, content)
  assert response.status_code == 200, response.text
  return response.json()["data"]


async def _set_org_number(session: AsyncSession, company: UUID, user: User, settings: str | None, row: str | None = None) -> None:
  await session.execute(
    text(
      "INSERT INTO company_settings (user_id, company_id, org_number) VALUES (:u, :c, :o) "
      + "ON CONFLICT (company_id) DO UPDATE SET org_number = EXCLUDED.org_number"
    ),
    {"u": user.id, "c": company, "o": settings},
  )
  await session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"c": company, "o": row})


async def _stored(session: AsyncSession, company: UUID, day: date, description: str, amount: int, status: str) -> None:
  values = {"transaktionsdatum": day, "transaktionstext": description, "belopp_skatteverket": amount, "status": status}
  await insert_row(session, "skattekonto_transactions", {"company_id": company, "dedup_key": f"id:{description}", **values})


async def test_answers_401_when_unauthenticated(app: FastAPI, company: UUID) -> None:
  assert (await anonymous(app, "POST", URL, files={"file": ("Kontoutdrag.csv", MODERN_CSV.encode())})).status_code == 401


async def test_answers_400_without_a_file(client: httpx.AsyncClient, company: UUID) -> None:
  response = await client.post(URL, data={"x": "y"})
  assert (response.status_code, response.json()["error"]["code"]) == (400, "SKATTEKONTO_FILE_NO_FILE")


async def test_refuses_a_file_over_10_mb(client: httpx.AsyncClient, company: UUID) -> None:
  response = await _post(client, "x" * (10 * 1024 * 1024 + 1))
  assert response.json()["error"]["code"] == "SKATTEKONTO_FILE_TOO_LARGE"


@pytest.mark.parametrize(("status", "refused"), [("completed", True), ("failed", False)])
async def test_refuses_a_file_whose_import_completed(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, status: str, refused: bool
) -> None:
  await insert_row(
    session,
    "skattekonto_file_imports",
    {
      "company_id": company,
      "user_id": user.id,
      "filename": "Kontoutdrag.csv",
      "file_hash": generate_file_hash(MODERN_CSV),
      "file_variant": "csv",
      "row_count": 2,
      "date_from": date(2026, 6, 6),
      "date_to": date(2026, 7, 11),
      "imported_count": 9,
      "status": status,
    },
  )
  response = await _post(client, MODERN_CSV)
  assert response.status_code == (409 if refused else 200)
  if refused:
    assert response.json()["error"]["code"] == "SKATTEKONTO_FILE_DUPLICATE"


async def test_refuses_a_file_that_is_no_statement(client: httpx.AsyncClient, company: UUID) -> None:
  response = await _post(client, BANK_CSV, "kontoutdrag-bank.csv")
  assert (response.status_code, response.json()["error"]["code"]) == (400, "SKATTEKONTO_FILE_NOT_RECOGNIZED")


async def test_answers_a_statement_that_does_not_sum_with_the_gap(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await _set_org_number(session, company, user, "556677-8899")
  with capture_logs() as logs:
    result = (await _parse(client, MODERN_CSV.replace('"23 490"', '"99 999"')))["parse_result"]
  assert result["sum_valid"] is False
  assert (result["opening_saldo"], result["events_sum"], result["closing_saldo"], result["sum_difference"]) == (-500, 23490, 99999, 76509)
  assert result["issues"] == [
    {"row": 0, "message": "Ingående saldo plus händelser (23490) stämmer inte med utgående saldo (99999); differens 76509", "severity": "error"}
  ]
  # The rows are still there: nothing is booked at import, so the user can import them and confirm the gap.
  assert len(result["rows"]) == 2
  [warning] = [entry for entry in logs if entry["event"] == "skattekonto file does not sum"]
  assert (warning["sumDifference"], warning["parsedRows"]) == (76509, 2)
  assert "Kostnadsränta" not in str(warning)


async def test_refuses_a_statement_without_readable_events(client: httpx.AsyncClient, company: UUID) -> None:
  empty = '"Testbolaget AB";"556677-8899";""\r\n"";"Ingående saldo 2026-05-03";"-500"\r\n"";"Utgående saldo 2026-08-01";"-500"'
  response = await _post(client, empty)
  assert (response.status_code, response.json()["error"]["code"]) == (400, "SKATTEKONTO_FILE_NO_ROWS")


async def test_reads_a_statement_and_splits_it_against_the_stored_rows(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await _set_org_number(session, company, user, "556677-8899")
  await _stored(session, company, date(2026, 6, 6), "Kostnadsränta", -10, "booked")
  data = await _parse(client)
  result = data["parse_result"]
  assert [(row["transaktionsdatum"], row["transaktionstext"], row["belopp"]) for row in result["rows"]] == [
    ("2026-06-06", "Kostnadsränta", -10),
    ("2026-07-11", "Inbetalning bokförd 260710", 24000),
  ]
  assert (result["closing_saldo"], result["sum_valid"], result["issues"]) == (23490, True, [])
  assert (data["filename"], data["org_number_mismatch"]) == ("Kontoutdrag.csv", False)
  assert (data["duplicate_row_indexes"], data["promotion_row_indexes"]) == ([0], [])
  assert re.fullmatch(r"[0-9a-f]{64}", data["file_hash"])


async def test_marks_the_row_that_books_an_upcoming_one(client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
  await _stored(session, company, date(2026, 7, 11), "Inbetalning bokförd 260710", 24000, "upcoming")
  data = await _parse(client)
  assert (data["duplicate_row_indexes"], data["promotion_row_indexes"]) == ([], [1])


@pytest.mark.parametrize(
  ("settings", "row", "mismatch"),
  [
    pytest.param("165566778899", None, False, id="the same number in 12 digits"),
    pytest.param(None, "5591112223", True, id="a number only on the company row"),
    pytest.param("5591112223", None, True, id="another company"),
  ],
)
async def test_compares_the_statements_org_number_with_the_companys(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, settings: str | None, row: str | None, mismatch: bool
) -> None:
  await _set_org_number(session, company, user, settings, row)
  assert (await _parse(client))["org_number_mismatch"] is mismatch


async def test_answers_500_when_the_rows_cannot_be_split(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  def broken(*_args: Any) -> None:
    raise RuntimeError("boom")

  monkeypatch.setattr("api.skatteverket.service.partition_file_rows", broken)
  response = await _post(client, MODERN_CSV)
  assert (response.status_code, response.json()["error"]["code"]) == (500, "SKATTEKONTO_FILE_PARSE_FAILED")
