"""POST /import/suppliers/parse (port of src/app/api/import/suppliers/__tests__/parse.test.ts), against the company's
suppliers."""

import json
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.fixtures.streamed_xlsx import XlsxSheet, streamed_xlsx
from api.tests.import_export.workbooks import xlsx
from api.tests.parties.conftest import anonymous, insert_supplier
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/import/suppliers/parse"


async def _post(client: httpx.AsyncClient, data: bytes, **fields: str) -> httpx.Response:
  return await client.post(URL, files={"file": ("leverantorer.xlsx", data)}, data=fields)


async def test_answers_401_when_unauthenticated(app: FastAPI, company: UUID) -> None:
  files = {"file": ("leverantorer.xlsx", xlsx([["Namn"], ["Acme AB"]]))}
  assert (await anonymous(app, "POST", URL, files=files)).status_code == 401


async def test_answers_400_without_a_file(client: httpx.AsyncClient, company: UUID) -> None:
  assert (await client.post(URL, data={"x": "y"})).status_code == 400


async def test_refuses_a_workbook_it_cannot_open_with_what_to_do(client: httpx.AsyncClient, company: UUID) -> None:
  response = await _post(client, streamed_xlsx(XlsxSheet(rows=[["Namn"], ["Acme AB"]]))[:600])
  assert response.status_code == 400
  error = response.json()["error"]
  assert error["code"] == "IMPORT_WORKBOOK_UNREADABLE"
  assert "spara den utan lösenord som Excel-arbetsbok (.xlsx) eller som CSV" in error["message"]
  assert "save it without a password as an Excel workbook (.xlsx) or as CSV" in error["message_en"]


async def test_marks_org_number_matches_and_same_name_rows_only_as_possible(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  by_org = await insert_supplier(session, company, user.id, name="Acme AB", org_number="5560217780")
  kontor = await insert_supplier(session, company, user.id, name="Kontorsvaror AB")
  response = await _post(client, xlsx([["Namn", "Orgnr"], ["Acme Sverige AB", "165560217780"], ["KONTORSVAROR AB", ""]], "Leverantörer"))
  assert response.status_code == 200
  data = response.json()["data"]
  acme, same_name = data["rows"]
  assert acme["duplicate_match"] == {"supplier_id": str(by_org), "matched_by": "org_number", "existing_name": "Acme AB"}
  assert acme["possible_duplicate"] is None
  assert same_name["duplicate_match"] is None
  assert same_name["possible_duplicate"] == {"supplier_id": str(kontor), "existing_name": "Kontorsvaror AB"}
  assert (data["sheet_name"], data["total_rows"], data["duplicate_count"]) == ("Leverantörer", 2, 1)


@pytest.mark.parametrize(
  ("overrides", "names", "org_number"),
  [
    ({}, ["Acme AB"], None),
    ({"org_number_col": 1}, ["Acme AB"], "5560217780"),
    ({"name_col": -1, "org_number_col": 1}, ["Acme AB"], "5560217780"),
    ({"name_col": None, "org_number_col": 1}, [], None),
  ],
  ids=["empty", "without the name column", "name column not found", "name column null"],
)
async def test_a_mapping_without_a_name_column_reads_the_first(
  client: httpx.AsyncClient, company: UUID, overrides: dict[str, int | None], names: list[str], org_number: str | None
) -> None:
  """`columns.name_col >= 0 ? columns.name_col : 0`: undefined and -1 fall back, null does not and names no row."""
  response = await _post(client, xlsx([["Namn", "Orgnr"], ["Acme AB", "5560217780"]]), column_overrides=json.dumps(overrides))
  assert response.status_code == 200
  data = response.json()["data"]
  assert data["detected_columns"] == overrides
  assert [row["name"] for row in data["rows"]] == names
  assert all(row["org_number"] == org_number for row in data["rows"])
