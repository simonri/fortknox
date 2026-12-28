"""POST /import/customers/parse (port of src/app/api/import/customers/__tests__/parse.test.ts). The TS mocked the register
the rows are matched against; here it is the company's customers."""

import time
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.fixtures.damaged_xlsx import damaged_xlsx
from api.tests.fixtures.streamed_xlsx import XlsxSheet, streamed_xlsx
from api.tests.import_export.workbooks import cut_off_xls, xlsx
from api.tests.parties.conftest import anonymous, insert_customer
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

URL = "/import/customers/parse"


async def _post(client: httpx.AsyncClient, data: bytes) -> httpx.Response:
  return await client.post(URL, files={"file": ("kunder.xlsx", data)})


async def _parse(client: httpx.AsyncClient, *rows: list[str]) -> dict[str, Any]:
  response = await _post(client, xlsx(rows, "Kunder"))
  assert response.status_code == 200, response.text
  return response.json()["data"]


@pytest.mark.asyncio
class TestParseCustomers:
  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    files = {"file": ("kunder.xlsx", xlsx([["Namn"], ["Acme AB"]]))}
    assert (await anonymous(app, "POST", URL, files=files)).status_code == 401

  async def test_answers_400_without_a_file(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(URL, data={"x": "y"})).status_code == 400

  async def test_refuses_a_workbook_it_cannot_open_with_what_to_do(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await _post(client, streamed_xlsx(XlsxSheet(rows=[["Namn"], ["Acme AB"]]))[:600])
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "IMPORT_WORKBOOK_UNREADABLE"
    assert "spara den utan lösenord som Excel-arbetsbok (.xlsx) eller som CSV" in error["message"]
    assert "save it without a password as an Excel workbook (.xlsx) or as CSV" in error["message_en"]

  async def test_refuses_an_old_excel_file_that_was_cut_off_the_same_way(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post(URL, files={"file": ("kunder.xls", cut_off_xls())})
    assert (response.status_code, response.json()["error"]["code"]) == (400, "IMPORT_WORKBOOK_UNREADABLE")

  async def test_refuses_damaged_compressed_data_with_the_same_400_at_once(self, client: httpx.AsyncClient, company: UUID) -> None:
    started = time.perf_counter()
    response = await _post(client, damaged_xlsx([["Namn"], ["Acme AB"], ["Beta AB"]], 0xFF))
    assert time.perf_counter() - started < 2
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "IMPORT_WORKBOOK_UNREADABLE"
    assert "Filen kunde inte läsas." in response.json()["error"]["message"]

  async def test_marks_number_matches_and_same_name_rows_only_as_possible(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_customer(session, company, user.id, org_number="5560217780")
    by_number = await insert_customer(session, company, user.id, name="Beta Sverige", customer_number="1002")
    anna = await insert_customer(session, company, user.id, name="Anna Svensson")

    data = await _parse(
      client,
      ["Kundnummer", "Namn", "Orgnr", "E-post"],
      ["1002", "Beta AB", "5560217780", ""],
      ["", "anna  svensson", "", ""],
      ["", "Gamma AB", "", ""],
    )

    beta, same_name, gamma = data["rows"]
    assert beta["duplicate_match"] == {"customer_id": str(by_number), "matched_by": "customer_number", "existing_name": "Beta Sverige"}
    assert beta["possible_duplicate"] is None
    assert same_name["duplicate_match"] is None
    assert same_name["possible_duplicate"] == {"customer_id": str(anna), "existing_name": "Anna Svensson"}
    assert (gamma["duplicate_match"], gamma["possible_duplicate"]) == (None, None)
    # A possible duplicate is not counted.
    assert data["duplicate_count"] == 1

  async def test_finds_a_number_from_its_12_digit_form_and_keeps_two_countries_apart(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    swedish = await insert_customer(session, company, user.id, org_number="5566778899")
    await insert_customer(session, company, user.id, name="Gamma SA", customer_type="eu_business", country="BE", org_number="BE0123456789")
    data = await _parse(client, ["Namn", "Orgnr"], ["Annan Stavning AB", "165566778899"])
    match = data["rows"][0]["duplicate_match"]
    assert (match["customer_id"], match["matched_by"]) == (str(swedish), "org_number")

  async def test_never_matches_an_individual_on_its_personnummer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    # Synthetic personnummer. Bertil's card still holds his in org_number.
    await insert_customer(session, company, user.id, name="Bertil", org_number="19900101-1234")
    by_email = await insert_customer(session, company, user.id, name="Cecilia B", email="ceci@example.test")
    by_number = await insert_customer(session, company, user.id, name="David B", customer_number="2001")
    by_name = await insert_customer(session, company, user.id, name="Eva Bengtsson")

    data = await _parse(
      client,
      ["Kundnummer", "Namn", "Orgnr", "E-post"],
      ["", "Bertil Bengtsson", "199001011234", ""],
      ["", "Cecilia Bengtsson", "19850505-4321", "ceci@example.test"],
      ["2001", "David Bengtsson", "19800303-3333", ""],
      ["", "Eva Bengtsson", "19750404-4444", ""],
    )

    bertil, cecilia, david, eva = data["rows"]
    assert {row["customer_type"] for row in data["rows"]} == {"individual"}
    assert (bertil["duplicate_match"], bertil["possible_duplicate"]) == (None, None)
    assert cecilia["duplicate_match"] == {"customer_id": str(by_email), "matched_by": "email", "existing_name": "Cecilia B"}
    assert david["duplicate_match"] == {"customer_id": str(by_number), "matched_by": "customer_number", "existing_name": "David B"}
    assert eva["duplicate_match"] is None
    assert eva["possible_duplicate"] == {"customer_id": str(by_name), "existing_name": "Eva Bengtsson"}
    assert data["duplicate_count"] == 2

  async def test_never_matches_an_individual_and_a_business_with_an_org_number(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_customer(session, company, user.id, name="Bengtsson Bygg AB", org_number="5566778899", email="firm@example.test")
    await insert_customer(session, company, user.id, name="Cecilia Bengtsson", customer_type="individual", email="ceci@example.test")

    data = await _parse(
      client,
      ["Namn", "Orgnr", "E-post"],
      ["Bertil Bengtsson", "19900101-1234", "firm@example.test"],
      ["Cecilia Konsult AB", "5560217780", "ceci@example.test"],
    )

    assert [row["customer_type"] for row in data["rows"]] == ["individual", "swedish_business"]
    assert [(row["duplicate_match"], row["possible_duplicate"]) for row in data["rows"]] == [(None, None)] * 2
    assert data["duplicate_count"] == 0
