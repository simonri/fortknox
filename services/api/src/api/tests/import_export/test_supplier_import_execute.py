"""POST /import/suppliers/execute (port of src/app/api/import/suppliers/__tests__/execute.test.ts), on the database."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.sie.suppliers import execute
from api.sie.suppliers.parser import parse_suppliers_file
from api.tests.parties.conftest import anonymous, as_viewer, insert_supplier, refuse
from api.tests.parties.conftest import row as table_row
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/import/suppliers/execute"
# The review step's own fields, which the wizard does not send (register-import-flow.ts rowsForExecute).
REVIEW_ONLY = {"is_valid", "validation_errors", "duplicate_match", "possible_duplicate"}


def _row(**overrides: Any) -> dict[str, Any]:
  return {
    "row_index": 2,
    "name": "Kontorsvaror AB",
    "supplier_type": "swedish_business",
    "org_number": None,
    "email": None,
    "phone": None,
    "address_line1": None,
    "address_line2": None,
    "postal_code": None,
    "city": None,
    "country": "SE",
    "vat_number": None,
    "bankgiro": None,
    "plusgiro": None,
    "bank_account": None,
    "iban": None,
    "bic": None,
    "default_payment_terms": 30,
    "default_currency": "SEK",
    "notes": None,
    **overrides,
  }


async def _import(client: httpx.AsyncClient, *rows: dict[str, Any], update: bool = False) -> dict[str, Any]:
  response = await client.post(URL, json={"rows": list(rows), "update_duplicates": update})
  assert response.status_code == 200, response.text
  return response.json()["data"]


def _counts(data: dict[str, Any]) -> tuple[int, int, int, int]:
  return data["created"], data["updated"], data["skipped"], data["failed"]


async def _suppliers(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  found = await session.execute(text("SELECT * FROM suppliers WHERE company_id = :c ORDER BY name"), {"c": company})
  return [dict(row) for row in found.mappings()]


async def _runs(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  found = await session.execute(text("SELECT kind, created_ids, updated_rows FROM register_import_runs WHERE company_id = :c"), {"c": company})
  return [dict(row) for row in found.mappings()]


class TestExecuteSuppliers:
  async def test_requires_a_signed_in_writer(self, app: FastAPI, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    body = {"rows": [_row()], "update_duplicates": False}
    assert (await anonymous(app, "POST", URL, json=body)).status_code == 401
    await as_viewer(session, company, user)
    assert (await client.post(URL, json=body)).status_code == 403
    assert await _suppliers(session, company) == []

  @pytest.mark.parametrize("rows", [[], [_row(confirmed_duplicate_of="Kontorsvaror AB")]], ids=["no rows", "a confirmation that is no id"])
  async def test_answers_400_to_a_bad_request(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, rows: list[dict[str, Any]]) -> None:
    assert (await client.post(URL, json={"rows": rows, "update_duplicates": True})).status_code == 400
    assert await _suppliers(session, company) == []

  async def test_creates_a_supplier_announces_it_and_records_the_run(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    announced: list[Any] = []

    async def emit(event: Any, **_kwargs: Any) -> None:
      announced.append(event)

    monkeypatch.setattr(execute.event_bus, "emit", emit)
    row = _row(org_number="16556021-7780", email="info@kontor.example", bankgiro="5050-1055", iban="SE4550000000058398257466", notes="Avtal 12")
    # The second row meets the supplier the first one created.
    assert _counts(await _import(client, row, _row(row_index=3, name="Kontor", org_number="5560217780"))) == (1, 0, 1, 0)
    [supplier] = await _suppliers(session, company)
    assert supplier["org_number"] == "5560217780"
    assert {key: supplier[key] for key in ("name", "email", "bankgiro", "iban", "notes")} == {
      key: row[key] for key in ("name", "email", "bankgiro", "iban", "notes")
    }
    [event] = announced
    assert (event.type, event.payload.supplier["id"], event.payload.company_id) == ("supplier.created", str(supplier["id"]), str(company))
    assert await _runs(session, company) == [{"kind": "suppliers", "created_ids": [supplier["id"]], "updated_rows": []}]

  async def test_matches_a_12_digit_org_number_to_the_stored_10_digit_one(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_supplier(session, company, user.id, name="Kontorsvaror AB", org_number="5560217780")
    assert _counts(await _import(client, _row(org_number="165560217780", phone="08-1"))) == (0, 0, 1, 0)
    [supplier] = await _suppliers(session, company)
    assert supplier["phone"] is None
    assert await _runs(session, company) == []

  @pytest.mark.parametrize(("file_terms", "expected"), [(None, 14), (0, 0)], ids=["none leaves them alone", "0 days is a term"])
  async def test_merges_the_terms_of_a_match(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, file_terms: int | None, expected: int
  ) -> None:
    card = await insert_supplier(session, company, user.id, name="Kontorsvaror AB", org_number="5560217780", default_payment_terms=14)
    await _import(client, _row(org_number="5560217780", default_payment_terms=file_terms), update=True)
    assert (await table_row(session, "suppliers", card))["default_payment_terms"] == expected

  @pytest.mark.parametrize(("file_terms", "expected"), [(0, 0), (None, 30)], ids=["0 days is kept", "none takes 30"])
  async def test_gives_a_new_supplier_its_terms(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, file_terms: int | None, expected: int
  ) -> None:
    await _import(client, _row(default_payment_terms=file_terms))
    assert (await _suppliers(session, company))[0]["default_payment_terms"] == expected

  @pytest.mark.parametrize("confirmed", [False, True])
  async def test_updates_a_same_name_supplier_only_when_the_user_confirmed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, confirmed: bool
  ) -> None:
    kontor = await insert_supplier(session, company, user.id, name="Kontorsvaror AB")
    row = _row(bankgiro="5050-1055", **({"confirmed_duplicate_of": str(kontor)} if confirmed else {}))
    assert _counts(await _import(client, row, update=True)) == ((0, 1, 0, 0) if confirmed else (1, 0, 0, 0))
    assert (await table_row(session, "suppliers", kontor))["bankgiro"] == ("5050-1055" if confirmed else None)
    if confirmed:
      [run] = await _runs(session, company)
      assert run["updated_rows"] == [{"id": str(kontor), "before": {"bankgiro": None}, "after": {"bankgiro": "5050-1055"}}]

  @pytest.mark.parametrize("update", [False, True])
  async def test_reports_a_row_the_database_refuses(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, update: bool) -> None:
    if update:
      await insert_supplier(session, company, user.id, name="Kontorsvaror AB", org_number="5560217780")
    await refuse(session, "suppliers", "BEFORE INSERT OR UPDATE")
    data = await _import(client, _row(org_number="5560217780"), update=update)
    assert (_counts(data), data["success"]) == ((0, 0, 0, 1), False)
    assert [(error["row_index"], error["name"]) for error in data["errors"]] == [(2, "Kontorsvaror AB")]
    assert data["errors"][0]["reason"]

  async def test_counts_a_concurrent_imports_row_as_skipped(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await refuse(session, "suppliers", "BEFORE INSERT", errcode="23505")
    assert _counts(await _import(client, _row())) == (0, 0, 1, 0)

  async def test_answers_500_when_the_import_breaks(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def broken(*_args: Any, **_kwargs: Any) -> None:
      raise RuntimeError("boom")

    monkeypatch.setattr(execute, "record_register_import_run", broken)
    response = await client.post(URL, json={"rows": [_row()], "update_duplicates": False})
    assert (response.status_code, response.json()["error"]["code"]) == (500, "REG_IMPORT_EXECUTE_FAILED")
    assert await _suppliers(session, company) == []


EU_SUPPLIER = {
  "name": "Exempel GmbH",
  "supplier_type": "eu_business",
  "email": "info@exempel.example",
  "country": "DE",
  "vat_number": "DE123456789",
  "default_currency": "EUR",
}
SWEDISH_SUPPLIER = {
  **EU_SUPPLIER,
  "name": "Exempel AB",
  "supplier_type": "swedish_business",
  "country": "SE",
  "vat_number": None,
  "default_currency": "SEK",
}
PHONE = {"phone": "+49 30 123456"}


class TestWhatTheFileStates:
  """An update keeps what the file does not state. Files go through the real parser, as the wizard sends them. The type
  picks the reverse charge the supplier's invoices book, so a guessed type must never replace its own."""

  async def _import_file(self, client: httpx.AsyncClient, csv: str, **picked: Any) -> dict[str, Any]:
    parsed = parse_suppliers_file(csv.encode(), "leverantorer.csv")
    rows = ({k: v for k, v in row.items() if k not in REVIEW_ONLY} | picked for row in parsed["rows"])
    return await _import(client, *rows, update=True)

  async def _changes(self, session: AsyncSession, supplier: UUID, before: dict[str, Any]) -> dict[str, Any]:
    after = await table_row(session, "suppliers", supplier)
    return {key: value for key, value in after.items() if key not in {"updated_at", "party_id"} and value != before[key]}

  @pytest.mark.parametrize(
    ("card", "csv", "expected"),
    [
      pytest.param(EU_SUPPLIER, "Namn,E-post,Telefon\nExempel GmbH,info@exempel.example,+49 30 123456\n", PHONE, id="no such columns"),
      pytest.param(EU_SUPPLIER, "Namn,E-post,Typ,Land,Valuta,Telefon\nExempel GmbH,info@exempel.example,,,,+49 30 123456\n", PHONE, id="empty cells"),
      pytest.param(EU_SUPPLIER, "Namn,E-post,Valuta\nExempel GmbH,info@exempel.example,XYZ\n", {}, id="an unknown currency"),
      pytest.param(
        SWEDISH_SUPPLIER,
        "Namn,E-post,Typ,Land,Valuta,VAT-nummer\nExempel AB,info@exempel.example,EU,DE,EUR,DE123456789\n",
        {"supplier_type": "eu_business", "country": "DE", "default_currency": "EUR", "vat_number": "DE123456789"},
        id="writes the type, country and currency it states",
      ),
      pytest.param(EU_SUPPLIER, "Namn,E-post,Typ\nExempel GmbH,info@exempel.example,Företag\n", {}, id="a word for any company"),
      pytest.param(
        SWEDISH_SUPPLIER,
        "Namn,E-post,VAT-nummer\nExempel AB,info@exempel.example,DE811234567\n",
        {"vat_number": "DE811234567"},
        id="a VAT number alone",
      ),
      pytest.param(
        SWEDISH_SUPPLIER,
        "Namn,E-post,Land\nExempel AB,info@exempel.example,DE\n",
        {"supplier_type": "eu_business", "country": "DE"},
        id="takes the type read when the own cannot have the country",
      ),
      pytest.param(
        EU_SUPPLIER,
        "Namn,E-post,Land\nExempel GmbH,info@exempel.example,Sverige\n",
        {"supplier_type": "swedish_business", "country": "SE"},
        id="an EU supplier placed in Sweden",
      ),
      pytest.param(
        EU_SUPPLIER,
        "Namn,E-post,Typ\nExempel GmbH,info@exempel.example,Svensk\n",
        {"supplier_type": "swedish_business", "country": "SE"},
        id="takes the country read for a type it names",
      ),
      # The customer import refuses such a row; the supplier register takes it.
      pytest.param(
        EU_SUPPLIER,
        "Namn,E-post,Typ,Land\nExempel GmbH,info@exempel.example,Svensk,DE\n",
        {"supplier_type": "swedish_business"},
        id="a type and country that disagree, as stated",
      ),
    ],
  )
  async def test_updates_only_what_the_file_states(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, card: dict[str, Any], csv: str, expected: dict[str, Any]
  ) -> None:
    supplier = await insert_supplier(session, company, user.id, **card)
    before = await table_row(session, "suppliers", supplier)
    assert _counts(await self._import_file(client, csv)) == (0, 1, 0, 0)
    assert await self._changes(session, supplier, before) == expected

  async def test_writes_the_type_the_user_picks_in_the_review_step(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    supplier = await insert_supplier(session, company, user.id, **SWEDISH_SUPPLIER)
    before = await table_row(session, "suppliers", supplier)
    # What the review step's type select sets on the row.
    await self._import_file(client, "Namn,E-post\nExempel AB,info@exempel.example\n", supplier_type="eu_business", supplier_type_stated="type")
    assert await self._changes(session, supplier, before) == {"supplier_type": "eu_business"}

  async def test_keeps_them_for_a_row_that_does_not_say_what_it_states(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    supplier = await insert_supplier(session, company, user.id, **EU_SUPPLIER)
    before = await table_row(session, "suppliers", supplier)
    # A wizard opened before the import said what a row states.
    assert _counts(await _import(client, _row(name="Exempel GmbH", email="info@exempel.example", **PHONE), update=True)) == (0, 1, 0, 0)
    assert await self._changes(session, supplier, before) == PHONE

  async def test_gives_a_new_supplier_the_defaults(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    assert _counts(await self._import_file(client, "Namn,E-post\nNy Leverantör AB,ny@leverantor.example\n")) == (1, 0, 0, 0)
    [supplier] = await _suppliers(session, company)
    assert (supplier["supplier_type"], supplier["country"], supplier["default_currency"]) == ("swedish_business", "SE", "SEK")
