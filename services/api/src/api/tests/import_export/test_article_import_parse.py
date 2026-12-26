"""POST /import/articles/parse (port of src/app/api/import/articles/__tests__/parse.test.ts)."""

import json
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.fixtures.streamed_xlsx import XlsxSheet, streamed_xlsx
from api.tests.import_export.workbooks import xlsx
from api.tests.parties.conftest import anonymous, insert_article
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

URL = "/import/articles/parse"
SHEET = [["Artikelnummer", "Benämning", "Pris"], ["A-1", "Konsulttimme", 1200], [None, "Resetid", 600], [None, "Ny tjänst", 900]]


async def _post(client: httpx.AsyncClient, data: bytes, filename: str = "artiklar.xlsx", overrides: str | None = None) -> httpx.Response:
  return await client.post(URL, files={"file": (filename, data)}, data={"column_overrides": overrides} if overrides is not None else {})


@pytest.mark.asyncio
class TestParseArticles:
  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", URL, files={"file": ("artiklar.xlsx", xlsx(SHEET))})).status_code == 401

  async def test_answers_400_without_a_file(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post(URL, data={"x": "y"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "REG_IMPORT_NO_FILE"

  async def test_refuses_a_workbook_it_cannot_open_with_what_to_do(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await _post(client, streamed_xlsx(XlsxSheet(rows=[["Benämning"], ["Acme AB"]]))[:600])
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "IMPORT_WORKBOOK_UNREADABLE"
    assert "spara den utan lösenord som Excel-arbetsbok (.xlsx) eller som CSV" in error["message"]
    assert "save it without a password as an Excel workbook (.xlsx) or as CSV" in error["message_en"]

  async def test_refuses_a_file_type_it_does_not_read(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await _post(client, b"x", "artiklar.pdf")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "REG_IMPORT_INVALID_FORMAT"
    assert response.json()["error"]["details"]["extension"] == ".pdf"

  async def test_refuses_a_file_over_10_mb(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await _post(client, b"x" * (10 * 1024 * 1024 + 1), "artiklar.csv")
    assert response.json()["error"]["code"] == "REG_IMPORT_FILE_TOO_LARGE"

  async def test_answers_a_size_halfway_between_two_tenths_rounded_up(self, client: httpx.AsyncClient, company: UUID) -> None:
    # 10.25 MiB: toFixed(1) rounds the tie up, Python's round to even.
    response = await _post(client, b"x" * 10747904, "artiklar.csv")
    assert response.json()["error"]["details"] == {"sizeMb": 10.3}

  @pytest.mark.parametrize("overrides", ["{not json", json.dumps({"name_col": -1})], ids=["not JSON", "refused by the schema"])
  async def test_refuses_column_overrides_it_cannot_use(self, client: httpx.AsyncClient, company: UUID, overrides: str) -> None:
    response = await _post(client, xlsx(SHEET), overrides=overrides)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "REG_IMPORT_INVALID_COLUMN_OVERRIDES"

  async def test_reads_the_columns_the_person_mapped(self, client: httpx.AsyncClient, company: UUID) -> None:
    columns = dict.fromkeys(
      (
        "article_number_col",
        "name_en_col",
        "type_col",
        "unit_col",
        "vat_rate_col",
        "revenue_account_col",
        "cost_price_col",
        "ean_col",
        "housework_type_col",
        "notes_col",
      )
    )
    overrides = json.dumps({**columns, "name_col": 0, "price_col": 2, "confidence": 1})
    response = await _post(client, xlsx(SHEET), overrides=overrides)
    assert response.status_code == 200
    [row] = response.json()["data"]["rows"]
    assert (row["name"], row["price_excl_vat"], row["article_number"]) == ("A-1", 1200, None)

  async def test_marks_number_matches_first_then_name_matches(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    by_number = await insert_article(session, company, user.id, name="Timme", article_number="A-1")
    by_name = await insert_article(session, company, user.id, name="resetid")

    response = await _post(client, xlsx(SHEET))

    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["total_rows"], data["duplicate_count"], data["filename"]) == (3, 2, "artiklar.xlsx")
    assert [row["duplicate_match"] for row in data["rows"]] == [
      {"article_id": str(by_number), "matched_by": "article_number", "existing_name": "Timme"},
      {"article_id": str(by_name), "matched_by": "name", "existing_name": "resetid"},
      None,
    ]
