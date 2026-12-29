"""POST /import/customers/execute (ports of src/app/api/import/customers/__tests__/execute.test.ts and
customers/execute/__tests__/route.test.ts). The TS queued the database's answers; here the import runs on the database.
Every personnummer is synthetic."""

import json
import re
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.customers.protect_personal_number import encrypt_customer_personal_number
from api.invoices import sync_draft_vat_headers
from api.models.user import User
from api.salary.service import decrypt_personnummer
from api.sie.customers import execute
from api.sie.customers.parser import parse_customers_file
from api.tests.invoicing.conftest import insert_invoice
from api.tests.invoicing.test_sync_draft_vat_headers import add_item
from api.tests.parties.conftest import anonymous, insert_customer
from api.tests.parties.conftest import row as table_row
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

URL = "/import/customers/execute"
PERSONAL_NUMBER = "19900101-1234"
CIPHERTEXT = re.compile(r"[0-9a-f]{76,255}")
# The review step's own fields, which the wizard does not send (register-import-flow.ts rowsForExecute).
REVIEW_ONLY = {"is_valid", "validation_errors", "duplicate_match", "possible_duplicate"}

type Counts = tuple[int, int, int, int]


def _row(**overrides: Any) -> dict[str, Any]:
  return {
    "row_index": 2,
    "name": "Acme AB",
    "customer_type": "swedish_business",
    "customer_number": None,
    "org_number": "5560217780",
    "email": None,
    "phone": None,
    "address_line1": None,
    "address_line2": None,
    "postal_code": None,
    "city": None,
    "country": "SE",
    "vat_number": None,
    "default_payment_terms": 30,
    "notes": None,
    **overrides,
  }


def _person(**overrides: Any) -> dict[str, Any]:
  return _row(**{"name": "Bertil Bengtsson", "customer_type": "individual", "org_number": PERSONAL_NUMBER, **overrides})


async def _import(client: httpx.AsyncClient, *rows: dict[str, Any], update: bool = False) -> dict[str, Any]:
  response = await client.post(URL, json={"rows": list(rows), "update_duplicates": update})
  assert response.status_code == 200, response.text
  return response.json()["data"]


async def _header(session: AsyncSession, invoice: UUID) -> dict[str, Any]:
  stored = await table_row(session, "invoices", invoice)
  return {key: stored[key] for key in ("vat_treatment", "moms_ruta", "reverse_charge_text")}


async def _allow_legacy_individuals(session: AsyncSession) -> None:
  """Cards from before customers_individual_no_org_number, which hold the personnummer in org_number."""
  await session.execute(text("ALTER TABLE customers DROP CONSTRAINT customers_individual_no_org_number"))


def _counts(data: dict[str, Any]) -> Counts:
  return data["created"], data["updated"], data["skipped"], data["failed"]


async def _customers(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  found = await session.execute(text("SELECT * FROM customers WHERE company_id = :c ORDER BY name"), {"c": company})
  return [dict(row) for row in found.mappings()]


async def _runs(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  found = await session.execute(text("SELECT kind, created_ids, updated_rows FROM register_import_runs WHERE company_id = :c"), {"c": company})
  return [dict(row) for row in found.mappings()]


@pytest.mark.asyncio
class TestExecuteCustomers:
  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", URL, json={"rows": [_row()], "update_duplicates": False})).status_code == 401

  @pytest.mark.parametrize(
    "rows",
    [[], [_row(customer_number="K" * 33)], [_row(confirmed_duplicate_of="Anna Svensson")], [_person(org_number="556677-8899")]],
    ids=["no rows", "a customer number over 32 characters", "a confirmation that is no id", "an individual with a company's number"],
  )
  async def test_answers_400_to_a_bad_request(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, rows: list[dict[str, Any]]) -> None:
    assert (await client.post(URL, json={"rows": rows, "update_duplicates": True})).status_code == 400
    assert await _customers(session, company) == []

  async def test_stores_the_customer_number_and_records_the_run(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    assert _counts(await _import(client, _row(customer_number=" 1001 "))) == (1, 0, 0, 0)
    [customer] = await _customers(session, company)
    assert customer["customer_number"] == "1001"
    assert await _runs(session, company) == [{"kind": "customers", "created_ids": [customer["id"]], "updated_rows": []}]

  async def test_accepts_a_row_from_before_the_number_existed(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    legacy = _row()
    del legacy["customer_number"]
    assert _counts(await _import(client, legacy)) == (1, 0, 0, 0)
    assert (await _customers(session, company))[0]["customer_number"] is None

  async def test_writes_the_number_onto_a_match_and_keeps_only_that_for_the_undo(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    card = await insert_customer(session, company, user.id, org_number="5560217780")
    assert _counts(await _import(client, _row(customer_number="1001"), update=True)) == (0, 1, 0, 0)
    assert (await table_row(session, "customers", card))["customer_number"] == "1001"
    [run] = await _runs(session, company)
    assert run["created_ids"] == []
    assert run["updated_rows"] == [{"id": str(card), "before": {"customer_number": None}, "after": {"customer_number": "1001"}}]

  async def test_leaves_the_number_alone_when_the_file_has_none(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    card = await insert_customer(session, company, user.id, org_number="5560217780", customer_number="7")
    await _import(client, _row(), update=True)
    assert (await table_row(session, "customers", card))["customer_number"] == "7"

  @pytest.mark.parametrize(("file_terms", "expected"), [(None, 14), (0, 0)], ids=["none leaves them alone", "0 days is a term"])
  async def test_merges_the_terms_of_a_match(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, file_terms: int | None, expected: int
  ) -> None:
    card = await insert_customer(session, company, user.id, org_number="5560217780", default_payment_terms=14)
    await _import(client, _row(default_payment_terms=file_terms), update=True)
    assert (await table_row(session, "customers", card))["default_payment_terms"] == expected

  @pytest.mark.parametrize(("file_terms", "expected"), [(None, 10), (0, 0)], ids=["none takes the company default", "0 days is kept"])
  async def test_gives_a_new_customer_its_terms(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, file_terms: int | None, expected: int
  ) -> None:
    await session.execute(
      text(
        "INSERT INTO company_settings (user_id, company_id, invoice_default_days) VALUES (:u, :c, 10) "
        + "ON CONFLICT (company_id) DO UPDATE SET invoice_default_days = 10"
      ),
      {"u": user.id, "c": company},
    )
    await _import(client, _row(default_payment_terms=file_terms))
    assert (await _customers(session, company))[0]["default_payment_terms"] == expected

  async def test_skips_a_match_without_update(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    card = await insert_customer(session, company, user.id, org_number="5560217780")
    assert _counts(await _import(client, _row(customer_number="1001"))) == (0, 0, 1, 0)
    assert (await table_row(session, "customers", card))["customer_number"] is None
    assert await _runs(session, company) == []


@pytest.mark.asyncio
class TestMatching:
  async def test_writes_a_12_digit_row_onto_the_10_digit_card(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_customer(session, company, user.id, org_number="5566778899")
    assert _counts(await _import(client, _row(org_number="165566778899"), update=True)) == (0, 1, 0, 0)

  async def test_never_writes_onto_another_countrys_card_with_the_same_digits(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_customer(session, company, user.id, name="Gamma SA", customer_type="eu_business", country="BE", org_number="BE0123456789")
    french = _row(name="Gamma SAS", customer_type="eu_business", org_number="FR0123456789", country="FR", vat_number="FR12345678901")
    assert _counts(await _import(client, french, update=True)) == (1, 0, 0, 0)

  async def test_matches_the_customer_number_before_the_org_number(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    by_org = await insert_customer(session, company, user.id, org_number="5560217780")
    by_number = await insert_customer(session, company, user.id, name="Acme Sverige", customer_number="1001")
    assert _counts(await _import(client, _row(customer_number="1001", phone="08-1"), update=True)) == (0, 1, 0, 0)
    assert [(await table_row(session, "customers", id_))["phone"] for id_ in (by_number, by_org)] == ["08-1", None]

  async def test_matches_the_customer_number_in_any_case(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_customer(session, company, user.id, name="Anna Svensson", customer_number="K-7")
    assert _counts(await _import(client, _row(customer_number="k-7 ", org_number=None))) == (0, 0, 1, 0)

  async def test_a_number_whose_customer_has_another_org_number_is_no_match(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    other = await insert_customer(session, company, user.id, name="Other AB", org_number="5562345678", customer_number="1001")
    data = await _import(client, _row(customer_number="1001"), update=True)
    assert data["updated"] == 0
    assert (await table_row(session, "customers", other))["name"] == "Other AB"

  async def test_dedups_a_number_repeated_in_the_file(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    rows = _row(name="Anna", org_number=None, customer_number="7"), _row(row_index=3, name="Anna S", org_number=None, customer_number="7")
    assert _counts(await _import(client, *rows)) == (1, 0, 1, 0)
    assert len(await _customers(session, company)) == 1

  @pytest.mark.parametrize("confirmed", [False, True])
  async def test_updates_a_same_name_customer_only_when_the_user_confirmed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, confirmed: bool
  ) -> None:
    anna = await insert_customer(session, company, user.id, name="Anna Svensson", customer_type="individual")
    row = _row(name="Anna Svensson", customer_type="individual", org_number=None, phone="0701234567")
    if confirmed:
      row["confirmed_duplicate_of"] = str(anna)
    data = await _import(client, row, update=True)
    assert _counts(data) == ((0, 1, 0, 0) if confirmed else (1, 0, 0, 0))
    assert (await table_row(session, "customers", anna))["phone"] == ("0701234567" if confirmed else None)


@pytest.mark.asyncio
class TestPersonalNumbers:
  async def test_stores_an_individuals_personnummer_encrypted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    announced: list[Any] = []

    async def emit(event: Any, **_kwargs: Any) -> None:
      announced.append(event)

    monkeypatch.setattr(execute.event_bus, "emit", emit)
    assert _counts(await _import(client, _person())) == (1, 0, 0, 0)
    [customer] = await _customers(session, company)
    assert customer["org_number"] is None
    assert CIPHERTEXT.fullmatch(customer["personal_number"])
    assert decrypt_personnummer(customer["personal_number"]) == PERSONAL_NUMBER
    # Listeners get the masked form, never the ciphertext.
    [event] = announced
    assert event.payload.customer["personal_number"] == "********-1234"

  async def test_keeps_a_business_org_number(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await _import(client, _row(org_number="5566778899"))
    [customer] = await _customers(session, company)
    assert (customer["org_number"], customer["personal_number"]) == ("5566778899", None)

  async def test_never_matches_an_individual_on_its_personnummer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await _allow_legacy_individuals(session)
    await insert_customer(session, company, user.id, name="Bertil", customer_type="individual", org_number=PERSONAL_NUMBER)
    assert _counts(await _import(client, _person(), update=True)) == (1, 0, 0, 0)

  async def test_matches_an_individual_on_its_number_or_email(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await _allow_legacy_individuals(session)
    legacy = await insert_customer(session, company, user.id, name="Bertil", customer_type="individual", org_number=PERSONAL_NUMBER)
    by_email = await insert_customer(
      session,
      company,
      user.id,
      name="Bertil B",
      customer_type="individual",
      email="bertil@example.test",
      personal_number=encrypt_customer_personal_number(PERSONAL_NUMBER),
    )
    by_number = await insert_customer(session, company, user.id, name="David B", customer_type="individual", customer_number="2001")
    david = _person(row_index=3, name="David Bengtsson", customer_number="2001", org_number="19800303-3333")
    assert _counts(await _import(client, _person(email="bertil@example.test"), david, update=True)) == (0, 2, 0, 0)
    names = [(await table_row(session, "customers", id_))["name"] for id_ in (legacy, by_email, by_number)]
    assert names == ["Bertil", "Bertil Bengtsson", "David Bengtsson"]

  async def test_moves_a_legacy_personnummer_and_keeps_it_out_of_the_undo_record(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await _allow_legacy_individuals(session)
    card = await insert_customer(session, company, user.id, name="Bertil", customer_type="individual", org_number=PERSONAL_NUMBER, email="bertil@example.test")
    data = await _import(client, _person(org_number=None, email="bertil@example.test", phone="070-1234567"), update=True)
    assert _counts(data) == (0, 1, 0, 0)
    stored = await table_row(session, "customers", card)
    assert stored["org_number"] is None
    assert decrypt_personnummer(stored["personal_number"]) == PERSONAL_NUMBER
    [run] = await _runs(session, company)
    assert run["updated_rows"] == [
      {"id": str(card), "before": {"name": "Bertil", "phone": None}, "after": {"name": "Bertil Bengtsson", "phone": "070-1234567"}}
    ]
    assert "19900101" not in json.dumps(run["updated_rows"])

  async def test_never_merges_an_individual_into_a_business_through_a_shared_email(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    firm = await insert_customer(session, company, user.id, name="Bengtsson Bygg AB", org_number="5566778899", email="bertil@example.test")
    assert _counts(await _import(client, _person(email="bertil@example.test"), update=True)) == (1, 0, 0, 0)
    assert (await table_row(session, "customers", firm))["org_number"] == "5566778899"
    [person] = [c for c in await _customers(session, company) if c["id"] != firm]
    assert person["org_number"] is None
    assert decrypt_personnummer(person["personal_number"]) == PERSONAL_NUMBER


REVERSE_CHARGE = {"vat_treatment": "reverse_charge", "moms_ruta": "39", "reverse_charge_text": "Omvänd skattskyldighet"}
STANDARD = {"vat_treatment": "standard_25", "moms_ruta": "05", "reverse_charge_text": None}
EU_CARD = {
  "name": "Acme GmbH",
  "customer_type": "eu_business",
  "email": "acme@example.test",
  "country": "DE",
  "vat_number": "DE123456789",
  "vat_number_validated": True,
}


@pytest.mark.asyncio
class TestOpenDrafts:
  """The open drafts follow the customer (#3481)."""

  # A file that states the type and the country.
  MADE_SWEDISH = _row(customer_type_stated="type", country_stated=True, org_number="5566778899", email="acme@example.test")

  @pytest.fixture
  def order(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the import did, in order: `sync` with the customers handed over, and `record`."""
    steps: list[str] = []
    sync, record = execute.sync_draft_vat_headers_for_changed_customers, execute.record_register_import_run

    async def spy_sync(*args: Any, **kwargs: Any) -> Any:
      result = await sync(*args, **kwargs)
      steps.append(f"sync {result.updated}/{len(result.unsynced)}")
      return result

    async def spy_record(*args: Any, **kwargs: Any) -> Any:
      steps.append("record")
      return await record(*args, **kwargs)

    monkeypatch.setattr(execute, "sync_draft_vat_headers_for_changed_customers", spy_sync)
    monkeypatch.setattr(execute, "record_register_import_run", spy_record)
    return steps

  async def _draft(self, session: AsyncSession, company: UUID, user: User) -> UUID:
    customer = await insert_customer(session, company, user.id, **EU_CARD)
    draft = await insert_invoice(session, company, user.id, customer_id=customer, **REVERSE_CHARGE)
    await add_item(session, draft, vat_rate=0, line_type="product")
    return draft

  def _took(self, monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """The import starts at 1000, and `seconds` have passed when the sync looks at the clock."""
    monkeypatch.setattr(execute, "now", lambda: 1000.0)
    monkeypatch.setattr(sync_draft_vat_headers, "_now", lambda: 1000.0 + seconds)

  async def test_moves_the_vat_header_before_the_run_is_recorded(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, order: list[str]
  ) -> None:
    draft = await self._draft(session, company, user)
    assert _counts(await _import(client, self.MADE_SWEDISH, update=True)) == (0, 1, 0, 0)
    assert await _header(session, draft) == STANDARD
    assert order == ["sync 1/0", "record"]

  async def test_syncs_no_customer_without_a_draft(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, order: list[str], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_customer(session, company, user.id, **EU_CARD)

    async def fail(*_args: Any) -> int:
      raise AssertionError("no card is read for a sync")

    monkeypatch.setattr(sync_draft_vat_headers, "sync_draft_vat_headers_for_customer", fail)
    await _import(client, self.MADE_SWEDISH, update=True)
    assert order == ["sync 0/0", "record"]
    assert len(await _runs(session, company)) == 1

  async def test_records_the_run_first_past_the_sync_deadline_then_syncs(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, order: list[str], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    draft = await self._draft(session, company, user)
    self._took(monkeypatch, 241)
    assert _counts(await _import(client, self.MADE_SWEDISH, update=True)) == (0, 1, 0, 0)
    assert order == ["sync 0/1", "record", "sync 1/0"]
    assert await _header(session, draft) == STANDARD

  async def test_starts_no_sync_past_the_last_deadline(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, order: list[str], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    draft = await self._draft(session, company, user)
    self._took(monkeypatch, 291)
    assert _counts(await _import(client, self.MADE_SWEDISH, update=True)) == (0, 1, 0, 0)
    assert order == ["sync 0/1", "record", "sync 0/1"]
    assert await _header(session, draft) == REVERSE_CHARGE

  async def test_reads_no_drafts_when_no_vat_field_changed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_customer(session, company, user.id, org_number="5566778899", email="acme@example.test")

    async def fail(*_args: Any) -> set[str]:
      raise AssertionError("no drafts lookup")

    monkeypatch.setattr(sync_draft_vat_headers, "_customers_with_following_drafts", fail)
    await _import(client, _row(org_number="5566778899", email="acme@example.test", phone="08-123456"), update=True)
    assert len(await _runs(session, company)) == 1


SWEDISH = {**EU_CARD, "customer_type": "swedish_business", "country": "SE", "vat_number": None, "vat_number_validated": False}
PERSON_ABROAD = {
  **EU_CARD,
  "name": "Anna Svensson",
  "customer_type": "individual",
  "email": "anna@example.test",
  "vat_number": None,
  "vat_number_validated": False,
}
SOLE_TRADER = {**SWEDISH, "name": "Ekfirman", "email": "ek@firman.example"}


@pytest.mark.asyncio
class TestWhatTheFileStates:
  """An update keeps what the file does not state. Files go through the real parser, as the wizard sends them."""

  async def _import_file(self, client: httpx.AsyncClient, csv: str) -> dict[str, Any]:
    parsed = parse_customers_file(csv.encode(), "kunder.csv")
    return await _import(client, *({k: v for k, v in row.items() if k not in REVIEW_ONLY} for row in parsed["rows"]), update=True)

  @pytest.mark.parametrize(
    ("card", "csv", "expected"),
    [
      pytest.param(EU_CARD, "Namn,E-post,Telefon\nAcme GmbH,acme@example.test,+49 30 123456\n", {"phone": "+49 30 123456"}, id="no such columns"),
      pytest.param(
        EU_CARD,
        "Namn,E-post,Kundtyp,Land,Telefon\nAcme GmbH,acme@example.test,,,+49 30 123456\n",
        {"phone": "+49 30 123456"},
        id="empty cells",
      ),
      pytest.param(
        SWEDISH,
        "Namn,E-post,Kundtyp,Land,VAT-nummer\nAcme GmbH,acme@example.test,EU,DE,DE123456789\n",
        {"customer_type": "eu_business", "country": "DE", "vat_number": "DE123456789"},
        id="writes the type and country it states",
      ),
      pytest.param(
        {**EU_CARD, "country": "SE", "vat_number": None, "vat_number_validated": False},
        "Namn,E-post,Telefon\nAcme GmbH,acme@example.test,+49 30 123456\n",
        {"phone": "+49 30 123456"},
        id="a customer that already breaks the country rule",
      ),
      pytest.param(PERSON_ABROAD, "Namn,E-post,Kundtyp\nAnna Svensson,anna@example.test,Privat\n", {}, id="a private person abroad keeps the country"),
      pytest.param(
        SWEDISH,
        "Namn,E-post,Land\nAcme GmbH,acme@example.test,DE\n",
        {"customer_type": "eu_business", "country": "DE"},
        id="takes the type read when the own cannot have the country",
      ),
      pytest.param(
        SOLE_TRADER,
        "Namn,E-post,Orgnr\nEkfirman,ek@firman.example,800101-1234\n",
        {"org_number": "800101-1234"},
        id="a business stays one with a personnummer-shaped number",
      ),
      pytest.param(EU_CARD, "Namn,E-post,Privatperson\nAcme GmbH,acme@example.test,Nej\n", {}, id="no in a private-person column"),
      pytest.param(EU_CARD, "Namn,E-post,Kundtyp\nAcme GmbH,acme@example.test,Företag\n", {}, id="a word for any company"),
      pytest.param(EU_CARD, "Namn,E-post,Typ,VAT-nummer\nAcme GmbH,acme@example.test,Företag,DE123456789\n", {}, id="Företag next to its own VAT number"),
      pytest.param(
        {**EU_CARD, "org_number": "800101-1234"},
        "Namn,E-post,Kundtyp,Land,Telefon\nAcme GmbH,acme@example.test,EU,DE,+49 30 123456\n",
        {"phone": "+49 30 123456"},
        id="a stored personnummer-shaped number is judged only against a new type",
      ),
      pytest.param(
        {**SOLE_TRADER, "customer_type": "individual"},
        "Namn,E-post,Privatperson\nEkfirman,ek@firman.example,Nej\n",
        {"customer_type": "swedish_business"},
        id="a private person becomes a company",
      ),
    ],
  )
  async def test_updates_only_what_the_file_states(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    company: UUID,
    user: User,
    card: dict[str, Any],
    csv: str,
    expected: dict[str, Any],
  ) -> None:
    customer = await insert_customer(session, company, user.id, **card)
    before = await table_row(session, "customers", customer)
    assert _counts(await self._import_file(client, csv)) == (0, 1, 0, 0)
    after = await table_row(session, "customers", customer)
    ignored = {"updated_at", "party_id", "vat_number_validated", "vat_number_validated_at"}
    assert {key: value for key, value in after.items() if key not in ignored and value != before[key]} == expected

  @pytest.mark.parametrize(
    ("card", "csv", "reason"),
    [
      pytest.param(
        {**EU_CARD, "country": "AT", "vat_number": "ATU12345678"},
        "Namn,E-post,Kundtyp,VAT-nummer\nAcme GmbH,acme@example.test,EU,DE811234567\n",
        "landsprefix",
        id="a VAT number against the country kept, next to its own type",
      ),
      pytest.param(EU_CARD, "Namn,E-post,VAT-nummer\nAcme GmbH,acme@example.test,SE556677889901\n", "landsprefix", id="a VAT number against the country kept"),
      pytest.param(
        PERSON_ABROAD,
        "Namn,E-post,Privatperson\nAnna Svensson,anna@example.test,Nej\n",
        "svenskt företag måste ha landet Sverige",
        id="not a private person, abroad",
      ),
      pytest.param(
        EU_CARD,
        "Namn,E-post,Orgnr\nAcme GmbH,acme@example.test,800101-1234\n",
        "personnummer, vilket ett utländskt företag inte kan ha",
        id="a personnummer-shaped number on a foreign business",
      ),
      pytest.param(
        {**EU_CARD, "name": "Acme SARL", "country": "FR", "vat_number": "FR12345678901"},
        "Namn,E-post,Land\nAcme SARL,acme@example.test,DE\n",
        "landsprefix",
        id="a country against another country's VAT number",
      ),
      pytest.param(
        {**SOLE_TRADER, "org_number": "800101-1234"},
        "Namn,E-post,Kundtyp,Land\nEkfirman,ek@firman.example,EU,DE\n",
        "personnummer",
        id="a foreign type on a sole trader",
      ),
    ],
  )
  async def test_refuses_a_row_that_breaks_the_customer_forms_rules(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, card: dict[str, Any], csv: str, reason: str
  ) -> None:
    customer = await insert_customer(session, company, user.id, **card)
    before = await table_row(session, "customers", customer)
    data = await self._import_file(client, csv)
    assert _counts(data) == (0, 0, 0, 1)
    assert reason in data["errors"][0]["reason"]
    assert await table_row(session, "customers", customer) == before

  async def test_gives_a_new_customer_the_defaults(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    assert _counts(await self._import_file(client, "Namn,E-post\nAcme AB,info@acme.example.test\n")) == (1, 0, 0, 0)
    [customer] = await _customers(session, company)
    assert (customer["customer_type"], customer["country"]) == ("swedish_business", "SE")

  async def test_leaves_the_open_drafts_alone_when_the_customer_kept_its_vat_fields(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, **EU_CARD)
    # A header the sync would rewrite.
    draft = await insert_invoice(session, company, user.id, customer_id=customer, vat_treatment="standard_25", moms_ruta="05")
    await add_item(session, draft, vat_rate=0, line_type="product")
    await self._import_file(client, "Namn,E-post,Telefon\nAcme GmbH,acme@example.test,+49 30 123456\n")
    assert await _header(session, draft) == STANDARD
