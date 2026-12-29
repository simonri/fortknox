"""Port of src/extensions/general/arcim-migration/lib/__tests__/repair-imported-registers.test.ts (30 cases, crm#1436): the
one-off repair of the cards older imports wrote. Each card gets what the import writes today from its provider's record, only
where it is still empty or still holds the old import's value, and a sole trader whose org number is a personnummer stays a
company: the provider's own type decides, never the number.

The TS answered every table itself. Here the cards, the source map, the consents, the trail and the progress row are real, on
a session of the run's own; only the provider is replaced, and a write the database refuses is refused by a trigger. One more
test runs several companies side by side on a scratch database, each on a connection of its own."""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common.execution_budget import execution_budget_signal
from api.customers.protect_personal_number import reveal_stored_customer_personal_number
from api.migration_providers import provider_data_fetcher
from api.migration_providers import repair_imported_registers as registers
from api.migration_providers.customer_match import CustomerCard
from api.migration_providers.fortnox_mapper import map_fortnox_to_customer, map_fortnox_to_supplier
from api.migration_providers.provider_data_fetcher import HydratedParties, hydrate_customers
from api.migration_providers.provider_errors import FortnoxApiError
from api.migration_providers.repair_imported_registers import (
  CardRepair,
  ChangedCard,
  CompanyStatements,
  RegisterRepairPlan,
  RegisterRepairTrail,
  apply_register_repairs,
  customer_repair,
  match_records,
  plan_register_repair,
  run_register_repair,
  source_record,
  supplier_repair,
)
from api.migration_providers.visma_mapper import map_visma_to_customer
from api.models.user import User
from api.tests.fixtures.pg import insert_company, insert_user
from api.tests.fixtures.scratch import scratch_database
from api.tests.import_export.arcim import Fake, Fakes, LogSpy, insert_bare_invoice, insert_consent, insert_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 10, 27, 8, tzinfo=UTC)
PNR = "19121212-1212"
CARDS = {f"c{n}": UUID(int=(4 << 76) | (8 << 60) | n) for n in range(1, 40)}
"""Card ids by the TS's names."""


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "register-repair-test-only")


class Clock:
  """The module's clock: real time, until a test moves it."""

  def __init__(self) -> None:
    self.ahead = 0.0

  def __call__(self) -> float:
    return time.time() * 1000 + self.ahead


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
  clock = Clock()
  monkeypatch.setattr(registers, "_now_ms", clock)
  return clock


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> LogSpy:
  spy = LogSpy()
  monkeypatch.setattr(registers, "log", spy)
  return spy


@pytest.fixture
def db(worker_session: AsyncSession) -> CompanyStatements:
  return CompanyStatements(worker_session)


# ── Cards and records ─────────────────────────────────────────────────────────────────────────────────────────────


def customer_row(**extra: Any) -> dict[str, Any]:
  empty = ("personal_number", "vat_number", "contact_person", "invoice_email_cc_addresses", "invoice_email_bcc_addresses", "email", "phone")
  address = ("address_line1", "address_line2", "postal_code", "city", "country", "notes")
  card = {"id": CARDS["c1"], "name": "Anna Andersson", "customer_number": "1", "customer_type": "swedish_business", "org_number": PNR}
  return {**card, **dict.fromkeys((*empty, *address)), "default_payment_terms": 30, **extra}


def supplier_row(**extra: Any) -> dict[str, Any]:
  empty = ("org_number", "vat_number", "email", "phone", "address_line1", "address_line2", "postal_code", "city", "country", "bankgiro")
  bank = ("plusgiro", "bank_account", "clearing_number", "account_number", "iban", "bic", "notes")
  card = {"id": CARDS["c1"], "name": "Lieferant GmbH", "supplier_type": "swedish_business", **dict.fromkeys((*empty, *bank))}
  return {**card, "default_payment_terms": 30, "default_currency": "SEK", **extra}


def fortnox_customer(**extra: Any) -> dict[str, Any]:
  return dict(map_fortnox_to_customer({"CustomerNumber": "1", "Name": "Anna Andersson", "OrganisationNumber": PNR, "Active": True, **extra}))


def fortnox_supplier(**extra: Any) -> dict[str, Any]:
  return dict(map_fortnox_to_supplier({"SupplierNumber": "7", "Name": "Lieferant GmbH", "Active": True, "CountryCode": "DE", **extra}))


def repaired(row: dict[str, Any], dto: dict[str, Any], *, source_mapped: bool = False) -> CardRepair:
  repair = customer_repair(row, dto, source_mapped, NOW)
  assert repair is not None
  return repair


def kinds(repair: CardRepair | None) -> list[str]:
  return [] if repair is None else list(repair.kinds)


class TestCustomerRepair:
  async def test_makes_the_private_person_fortnox_names_a_private_customer_its_personnummer_encrypted(self) -> None:
    repair = repaired(customer_row(), fortnox_customer(Type="PRIVATE", Phone1="070-123 45 67", CountryCode="SE"))
    assert set(repair.kinds) == {"private", "filled"}
    assert (repair.correct["customer_type"], repair.correct["org_number"]) == ("individual", None)
    assert reveal_stored_customer_personal_number(repair.correct["personal_number"]) == PNR
    assert repair.guard == {"customer_type": "swedish_business", "org_number": PNR, "personal_number": None}
    # The revert reads the personnummer back from the card; it is never kept twice.
    assert repair.was == {"customer_type": "swedish_business"}
    assert repair.fill == {"phone": "070-123 45 67", "country": "SE"}

  async def test_takes_the_personnummer_from_the_record_when_the_card_has_no_number_and_fills_no_org_number(self) -> None:
    repair = repaired(customer_row(org_number=None), fortnox_customer(Type="PRIVATE"))
    assert reveal_stored_customer_personal_number(repair.correct["personal_number"]) == PNR
    assert repair.kinds == ["private"]

  async def test_leaves_a_sole_trader_a_company_whatever_its_number_looks_like(self) -> None:
    assert "private" not in kinds(customer_repair(customer_row(), fortnox_customer(Type="COMPANY"), False, NOW))

  async def test_never_retypes_a_card_someone_gave_a_real_org_number_or_a_personal_number(self) -> None:
    private = fortnox_customer(Type="PRIVATE")
    assert "private" not in kinds(customer_repair(customer_row(org_number="556677-8899"), private, False, NOW))
    assert "private" not in kinds(customer_repair(customer_row(personal_number="sealed"), private, False, NOW))

  async def test_makes_a_swedish_card_without_a_country_the_eu_business_its_record_names_with_its_terms(self) -> None:
    record = {"OrganisationNumber": "", "CountryCode": "DE", "VATNumber": "DE123456788", "TermsOfPayment": "10"}
    repair = repaired(customer_row(name="Kunde GmbH", org_number=None), fortnox_customer(Name="Kunde GmbH", Type="COMPANY", **record))
    assert repair.correct == {"customer_type": "eu_business", "default_payment_terms": 10}
    assert repair.guard == {"customer_type": "swedish_business", "default_payment_terms": 30}
    assert repair.fill == {"country": "DE", "vat_number": "DE123456788"}
    # A country on the card was someone's choice, and the type with it.
    chosen = customer_row(name="Kunde GmbH", org_number=None, country="SE")
    assert "foreign" not in kinds(customer_repair(chosen, fortnox_customer(Name="Kunde GmbH", Type="COMPANY", **record), False, NOW))

  async def test_archives_only_a_card_the_import_made_from_a_record_marked_inactive(self) -> None:
    inactive = fortnox_customer(Type="COMPANY", Active=False)
    assert repaired(customer_row(), inactive, source_mapped=True).correct == {"archived_at": NOW}
    assert "archived" not in kinds(customer_repair(customer_row(), inactive, False, NOW))

  async def test_answers_nothing_for_a_card_that_is_already_right(self) -> None:
    card = customer_row(customer_type="individual", org_number=None, personal_number="sealed", country="SE", phone="070-1")
    assert customer_repair(card, fortnox_customer(Type="PRIVATE", CountryCode="SE", Phone1="070-1"), False, NOW) is None

  async def test_reads_vismas_private_flag_the_same_way(self) -> None:
    record = {"Id": "v-1", "CustomerNumber": "1", "Name": "Anna Andersson", "IsPrivatePerson": True, "IsActive": True, "CorporateIdentityNumber": PNR}
    assert "private" in kinds(customer_repair(customer_row(), map_visma_to_customer(record), False, NOW))


class TestSupplierRepair:
  async def test_gives_a_foreign_supplier_its_country_vat_number_iban_and_bic_its_eu_type_and_its_currency(self) -> None:
    bank = {"iban": "DE89370400440532013000", "bic": "COBADEFFXXX"}
    record = fortnox_supplier(VATNumber="DE812345673", IBAN=bank["iban"], BIC=bank["bic"], Currency="EUR")
    repair = supplier_repair(supplier_row(), record, False, NOW)
    assert repair is not None
    assert repair.fill == {"country": "DE", "vat_number": "DE812345673", **bank}
    assert repair.correct == {"supplier_type": "eu_business", "default_currency": "EUR"}
    assert repair.guard == {"supplier_type": "swedish_business", "default_currency": "SEK"}

  async def test_never_replaces_a_currency_or_type_someone_set(self) -> None:
    card = supplier_row(supplier_type="non_eu_business", country="DE", default_currency="USD")
    assert supplier_repair(card, fortnox_supplier(Currency="EUR"), False, NOW) is None


class TestMatchRecords:
  async def test_finds_the_card_through_the_source_map_else_by_identity_and_never_an_inactive_record_the_import_left_out(self) -> None:
    def record(number: str, **extra: Any) -> registers.SourceRecord:
      found = source_record("fortnox", "customers", fortnox_customer(**{"CustomerNumber": number, "Name": f"Kund {number}", "OrganisationNumber": "", **extra}))
      assert found is not None
      return found

    records = [record("1"), record("2", OrganisationNumber="556677-8899"), record("3", Active=False, Name="Anna")]
    cards = [CustomerCard("c1"), CustomerCard("c2", ("5566778899",)), CustomerCard("c3", name="anna")]
    by_resource: dict[registers.Resource, Sequence[CustomerCard]] = {"customers": cards, "suppliers": []}
    matches = match_records(records, by_resource, {"customers:1": ["c1"]})
    assert [(m.key, m.card_id, m.source_mapped) for m in matches] == [("customers:1", "c1", True), ("customers:2", "c2", False)]
    # From a cursor on, only what is left.
    assert [m.key for m in match_records(records, by_resource, {"customers:1": ["c1"]}, "customers:2")] == ["customers:2"]

  async def test_builds_a_source_record_for_a_supplier_with_its_keys(self) -> None:
    record = source_record("fortnox", "suppliers", fortnox_supplier(Name="Leverantör AB", OrganisationNumber="556677-8899"))
    assert record is not None
    assert (record.facts.identity, record.facts.name) == ("5566778899", "leverantör ab")


# ── A company at the provider ─────────────────────────────────────────────────────────────────────────────────────


class Company:
  """A company whose customers an import brought from Fortnox, and Fortnox itself."""

  def __init__(self, session: AsyncSession, company_id: UUID, user_id: UUID, fakes: Fakes) -> None:
    self.session, self.company_id, self.user_id = session, company_id, user_id
    self.id = str(company_id)
    self.resolve: Fake = fakes.patch(registers, "resolve_consent", {"accessToken": "token", "consent": {}})
    self.pages: Fake = fakes.patch(registers, "fetch_migration_page", self.listing("1"))
    self.hydrate: Fake = fakes.patch(registers, "hydrate_customers", self.details(Type="PRIVATE"))
    self.hydrate_suppliers: Fake = fakes.patch(registers, "hydrate_suppliers")

  @staticmethod
  def listing(*numbers: str) -> Callable[..., dict[str, Any]]:
    """The customers' list form, a page of all of them; no suppliers."""
    items = [fortnox_customer(CustomerNumber=number) for number in numbers]
    return lambda _provider, _token, _company, resource, _page: {"items": items if resource == "customers" else [], "nextPage": None, "total": len(items)}

  @staticmethod
  def details(refused: Callable[[str], bool] = lambda _token: False, **extra: Any) -> Callable[..., HydratedParties]:
    """Fortnox's detail form for every customer, except on a token it refuses."""

    def hydrated(_provider: str, token: str, _company: Any, dtos: list[dict[str, Any]], _budget: float) -> HydratedParties:
      if refused(token):
        error = FortnoxApiError("Fortnox API error: 401", 401)
        return HydratedParties(dtos, frozenset(dto["id"] for dto in dtos), {"needed": len(dtos), "abortedBy": "auth"}, error)
      return HydratedParties([fortnox_customer(CustomerNumber=dto["id"], **extra) for dto in dtos])

    return hydrated

  async def consent(self) -> str:
    return await insert_consent(self.session, self.company_id)

  async def customer(self, name: str = "c1", *, number: str | None = "1", **over: Any) -> UUID:
    """A card, mapped to the record `number`."""
    card = {key: value for key, value in customer_row(id=CARDS[name], **over).items() if value is not None}
    card_id = await insert_row(self.session, "customers", company_id=self.company_id, user_id=self.user_id, **card)
    if number is not None:
      source = {"provider": "fortnox", "account_key": "5560000000", "resource": "customers", "source_id": number, "target_id": card_id}
      await insert_row(self.session, "migration_source_records", company_id=self.company_id, user_id=self.user_id, **source)
    return card_id

  async def card(self, name: str = "c1") -> dict[str, Any]:
    found = await self.session.execute(text("SELECT * FROM customers WHERE id = :id"), {"id": CARDS[name]})
    return dict(found.mappings().one())

  async def progress(self) -> dict[str, Any] | None:
    found = await self.session.execute(text("SELECT * FROM register_repair_progress WHERE company_id = :c"), {"c": self.company_id})
    row = found.mappings().one_or_none()
    return dict(row) if row else None

  async def set_progress(self, **over: Any) -> None:
    row = {
      "next_key": None,
      "attempts": 1,
      "counts": '{"terms": 1}',
      "changed": json.dumps([{"resource": "customers", "id": "c0", "kinds": ["terms"]}]),
      **over,
    }
    await self.session.execute(
      text("""INSERT INTO register_repair_progress (company_id, provider, next_key, attempts, counts, changed)
              VALUES (:c, 'fortnox', :next_key, :attempts, CAST(:counts AS jsonb), CAST(:changed AS jsonb))"""),
      {"c": self.company_id, **row},
    )

  async def refuse(self, table: str, event: str, condition: str) -> None:
    """The database refuses the statements `condition` names."""
    await self.session.execute(
      text("""CREATE FUNCTION test_refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'statement timeout' USING ERRCODE = '57014'; END $$""")
    )
    await self.session.execute(text(f"CREATE TRIGGER test_refuse BEFORE {event} ON {table} FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION test_refuse()"))


@pytest.fixture
def books(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Company:
  return Company(session, company, user.id, Fakes(monkeypatch))


class TestPlan:
  @staticmethod
  async def _plan(db: CompanyStatements, books: Company, *, start: str | None = None, seconds: float = 60) -> RegisterRepairPlan:
    return await plan_register_repair(db, books.id, "fortnox", start=start, deadline=time.time() * 1000 + seconds * 1000, now=NOW)

  @staticmethod
  def _ages(books: Company) -> None:
    """A stored token that aged out; a refresh after its 401 hands out a fresh one."""
    books.resolve.answer = lambda _company, _consent, rejected_access_token=None: {"accessToken": "fresh" if rejected_access_token == "aged" else "aged"}

  async def test_reads_fortnoxs_own_record_for_every_matched_card_and_plans_the_repair_from_it(self, db: CompanyStatements, books: Company) -> None:
    await books.consent()
    await books.customer()
    plan = await self._plan(db, books)
    assert len(books.hydrate.calls) == 1
    assert plan.state == "fetched"
    assert [(r.id, "private" in r.kinds) for r in plan.repairs] == [(str(CARDS["c1"]), True)]
    # The key is where a run that stops writing resumes.
    assert [r.key for r in plan.repairs] == ["customers:1"]

  async def test_leaves_out_a_record_whose_detail_could_not_be_read(self, db: CompanyStatements, books: Company) -> None:
    await books.consent()
    await books.customer()
    books.hydrate.answer = lambda *args: HydratedParties([fortnox_customer(Type="PRIVATE")], frozenset({"1"}))
    assert await self._plan(db, books) == RegisterRepairPlan("fetched")

  async def test_reads_a_record_fortnox_lists_twice_once_and_decides_from_its_detail(
    self, db: CompanyStatements, books: Company, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await books.consent()
    await books.customer()
    books.pages.answer = books.listing("1", "1")
    # The real reader: a second request, which fails, would leave the list form in place of the detail already read.
    books.hydrate.answer = hydrate_customers
    detail = Fakes(monkeypatch).patch(provider_data_fetcher._fortnox_client, "get", FortnoxApiError("Fortnox API error: 500", 500))
    detail.once = [{"Customer": {"CustomerNumber": "1", "Name": "Anna Andersson", "OrganisationNumber": PNR, "Active": True, "Type": "PRIVATE"}}]
    plan = await self._plan(db, books)
    assert len(detail.calls) == 1
    assert [(r.key, "private" in r.kinds) for r in plan.repairs] == [("customers:1", True)]

  async def test_refreshes_a_token_fortnox_retired_partway_through_once_and_reads_on(self, db: CompanyStatements, books: Company) -> None:
    consent = await books.consent()
    await books.customer()
    self._ages(books)
    books.hydrate.answer = books.details(lambda token: token == "aged", Type="PRIVATE")
    plan = await self._plan(db, books)
    assert books.resolve.calls[-1] == ((books.id, consent), {"rejected_access_token": "aged"})
    assert (plan.state, [r.id for r in plan.repairs]) == ("fetched", [str(CARDS["c1"])])

  async def test_calls_the_connection_expired_when_fortnox_refuses_the_fresh_token_too(self, db: CompanyStatements, books: Company) -> None:
    await books.consent()
    await books.customer()
    self._ages(books)
    books.hydrate.answer = books.details(lambda _token: True)
    plan = await self._plan(db, books)
    assert len(books.resolve.calls) == 2
    assert (plan.state, plan.repairs, plan.next) == ("consent_expired", [], None)

  async def test_stops_listing_at_the_deadline_and_keeps_the_cursor(self, db: CompanyStatements, books: Company, clock: Clock) -> None:
    await books.consent()

    def first_page(*_: Any) -> dict[str, Any]:
      # A register of many pages; the second one would start after the deadline.
      clock.ahead = 60_001
      return {"items": [fortnox_customer()], "nextPage": 2, "total": 5000}

    books.pages.answer = first_page
    assert await self._plan(db, books, start="customers:120") == RegisterRepairPlan("out_of_time", next="customers:120")
    assert len(books.pages.calls) == 1
    assert books.hydrate.calls == []

  async def test_aborts_a_register_page_still_in_flight_at_the_deadline_and_keeps_the_cursor(self, db: CompanyStatements, books: Company) -> None:
    await books.consent()

    async def endless(*_: Any) -> None:
      # A provider page that only ends when its request is aborted.
      signal, aborted = execution_budget_signal(), asyncio.Event()
      assert signal is not None
      signal.add_event_listener(aborted.set)
      await asyncio.wait_for(aborted.wait(), 5)
      raise signal.reason

    books.pages.answer = endless
    assert await self._plan(db, books, start="customers:120", seconds=0.05) == RegisterRepairPlan("out_of_time", next="customers:120")
    assert len(books.pages.calls) == 1

  async def test_answers_the_first_batch_it_did_not_read_when_the_details_run_out_of_time(
    self, db: CompanyStatements, books: Company, clock: Clock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await books.consent()
    await books.customer(number="001")
    await books.customer("c2", number="055", org_number="19121212-1220")
    books.pages.answer = books.listing("001", "055")
    monkeypatch.setattr(registers, "_BATCH_SIZE", 1)
    details = books.details(Type="PRIVATE")

    def slow(*args: Any) -> HydratedParties:
      clock.ahead = 60_001
      return details(*args)

    books.hydrate.answer = slow
    plan = await self._plan(db, books)
    assert ([r.key for r in plan.repairs], plan.next) == (["customers:001"], "customers:055")

  async def test_plans_nothing_for_a_company_whose_connection_is_gone(self, db: CompanyStatements, books: Company) -> None:
    assert await self._plan(db, books) == RegisterRepairPlan("no_consent")
    assert books.resolve.calls == []


# ── Writing ───────────────────────────────────────────────────────────────────────────────────────────────────────


def fill_and_correct(name: str, *, phone: bool = True) -> CardRepair:
  """A card that gets a phone filled and its payment terms corrected."""
  repair = repaired(customer_row(id=CARDS[name]), fortnox_customer(Type="COMPANY", TermsOfPayment="10", **({"Phone1": "070-1"} if phone else {})))
  repair.key = f"customers:{name[1:]}"
  return repair


class TestApply:
  async def test_writes_a_correction_only_while_the_card_holds_what_it_was_decided_on_and_never_archives_an_invoiced_card(
    self, db: CompanyStatements, books: Company
  ) -> None:
    await books.customer()
    await books.customer("c2", number="2", org_number="556677-8899")
    await books.customer("c3", number="3")
    invoice = await insert_bare_invoice(books.session, books.company_id, books.user_id, "1001")
    await books.session.execute(text("UPDATE invoices SET customer_id = :c WHERE id = :i"), {"c": CARDS["c2"], "i": invoice})
    repairs = [
      repaired(customer_row(), fortnox_customer(Type="PRIVATE")),
      repaired(customer_row(id=CARDS["c2"], org_number="556677-8899"), fortnox_customer(Type="COMPANY", Active=False), source_mapped=True),
      # Someone gave this card another org number since it was read.
      repaired(customer_row(id=CARDS["c3"], org_number="19121212-1220"), fortnox_customer(Type="PRIVATE")),
    ]
    applied = await apply_register_repairs(db, books.id, repairs, concurrency=1)
    assert applied.stopped_at is None
    assert [(card["id"], card["kinds"]) for card in applied.changed] == [(str(CARDS["c1"]), ["private"])]
    private = await books.card()
    assert (private["customer_type"], private["org_number"]) == ("individual", None)
    assert reveal_stored_customer_personal_number(private["personal_number"]) == PNR
    assert (await books.card("c2"))["archived_at"] is None
    assert (await books.card("c3"))["customer_type"] == "swedish_business"

  async def test_answers_a_failed_write_only_once_every_other_writer_has_finished_the_card_in_hand(self, db: CompanyStatements, books: Company) -> None:
    for name in ("c1", "c2", "c3"):
      await books.customer(name, number=None)
    await books.refuse("customers", "UPDATE", f"OLD.id = '{CARDS['c2']}' AND NEW.default_payment_terms = 10")
    # c1's hand-over is still running when c2's correction fails.
    release = asyncio.Event()
    handed_over: dict[str, list[str]] = {}

    async def on_changed(card: ChangedCard) -> None:
      if card["id"] == str(CARDS["c1"]):
        await release.wait()
      handed_over[card["id"]] = list(card["kinds"])

    outcome = asyncio.ensure_future(
      apply_register_repairs(db, books.id, [fill_and_correct(name) for name in ("c1", "c2", "c3")], concurrency=3, on_changed=on_changed)
    )
    while len(handed_over) < 2:
      await asyncio.sleep(0.01)
    await asyncio.sleep(0.02)
    assert not outcome.done()

    release.set()
    with pytest.raises(RuntimeError, match=r"^customers: statement timeout$"):
      await outcome
    # c2's phone was filled before its correction failed: that is a change too.
    assert handed_over == {str(CARDS["c1"]): ["filled", "terms"], str(CARDS["c2"]): ["filled"], str(CARDS["c3"]): ["filled", "terms"]}
    assert [((await books.card(name))["phone"], (await books.card(name))["default_payment_terms"]) for name in ("c1", "c2")] == [("070-1", 10), ("070-1", 30)]

  async def test_starts_no_card_after_the_deadline_and_says_where_it_stopped(self, db: CompanyStatements, books: Company, clock: Clock) -> None:
    for name in ("c1", "c2", "c3"):
      await books.customer(name, number=None)
    deadline = clock() + 60_000
    recorded: list[str] = []

    async def on_changed(card: ChangedCard) -> None:
      recorded.append(card["id"])
      # The run's time is up once the second card is on the trail.
      if len(recorded) == 2:
        clock.ahead = 60_001

    repairs = [fill_and_correct(name, phone=False) for name in ("c1", "c2", "c3")]
    applied = await apply_register_repairs(db, books.id, repairs, concurrency=1, deadline=deadline, on_changed=on_changed)
    assert recorded == [card["id"] for card in applied.changed] == [str(CARDS["c1"]), str(CARDS["c2"])]
    assert applied.stopped_at == "customers:3"
    assert [(await books.card(name))["default_payment_terms"] for name in ("c1", "c2", "c3")] == [10, 10, 30]


class TestTrail:
  @pytest.fixture
  def append(self, monkeypatch: pytest.MonkeyPatch) -> Fake:
    return Fakes(monkeypatch).patch(registers, "append_register_repair_changed")

  @staticmethod
  def _card(name: str) -> ChangedCard:
    return {"resource": "customers", "id": name, "kinds": ["terms"]}

  @staticmethod
  def _appended(append: Fake) -> list[list[str]]:
    return [[card["id"] for card in cards] for _, _, cards in append.args]

  async def test_appends_in_batches_of_25_and_the_rest_when_the_company_is_done(self, db: CompanyStatements, append: Fake) -> None:
    trail = RegisterRepairTrail(db, "company-1", "fortnox", lambda: 0)
    names = [f"c{n}" for n in range(1, 31)]
    for name in names:
      await trail.add(self._card(name))
    # A run ended now would lose the 5 cards since the last append.
    assert self._appended(append) == [names[:25]]
    await trail.flush()
    assert self._appended(append) == [names[:25], names[25:]]
    assert trail.unrecorded == []

  async def test_appends_what_it_holds_once_a_second_has_passed(self, db: CompanyStatements, append: Fake) -> None:
    now = SimpleNamespace(ms=0)
    trail = RegisterRepairTrail(db, "company-1", "fortnox", lambda: now.ms)
    await trail.add(self._card("c1"))
    now.ms = 1_001
    await trail.add(self._card("c2"))
    assert self._appended(append) == [["c1", "c2"]]

  async def test_keeps_the_cards_an_append_did_not_take_for_the_end_of_the_run(self, db: CompanyStatements, append: Fake, log: LogSpy) -> None:
    append.once = [RuntimeError("statement timeout")]
    trail = RegisterRepairTrail(db, "company-1", "fortnox", lambda: 0)
    names = [f"c{n}" for n in range(1, 27)]
    for name in names:
      await trail.add(self._card(name))
    await trail.flush()
    assert self._appended(append) == [names[:25], names[25:]]
    assert [card["id"] for card in trail.unrecorded] == names[:25]
    assert len(log.of("warn")) == 1


# ── The cron run ──────────────────────────────────────────────────────────────────────────────────────────────────


type Run = Callable[[], Awaitable[dict[str, Any]]]


class TestRun:
  @pytest.fixture
  def run(self, session: AsyncSession, worker_session: AsyncSession, clock: Clock, monkeypatch: pytest.MonkeyPatch) -> Run:
    @asynccontextmanager
    async def own() -> AsyncIterator[AsyncSession]:
      yield worker_session

    monkeypatch.setattr(registers, "AsyncSessionMaker", own)
    return lambda: run_register_repair(worker_session, clock() + 120_000)

  async def test_puts_the_changed_cards_on_the_trail_and_records_the_outcome(self, books: Company, run: Run) -> None:
    await books.consent()
    await books.customer()
    await books.set_progress()
    assert await run() == {"pending": 1, "worked": 1, "finished": 1, "changed": 1, "errors": 0}
    progress = await books.progress()
    assert progress is not None
    assert (progress["provider"], progress["outcome"], progress["attempts"], progress["counts"]) == ("fortnox", "done", 1, {"terms": 1, "private": 1})
    assert progress["changed"] == [
      {"resource": "customers", "id": "c0", "kinds": ["terms"]},
      {"resource": "customers", "id": str(CARDS["c1"]), "kinds": ["private"], "was": {"customer_type": "swedish_business"}},
    ]
    # It has an outcome now: the next run leaves it alone.
    assert (await run())["pending"] == 0

  async def test_appends_at_the_end_of_the_run_what_the_first_append_did_not_take(
    self, books: Company, run: Run, log: LogSpy, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await books.consent()
    await books.customer()
    await books.set_progress()
    real, calls = registers.append_register_repair_changed, []

    async def fails_once(*args: Any) -> None:
      calls.append(args)
      if len(calls) == 1:
        raise RuntimeError("statement timeout")
      await real(*args)

    monkeypatch.setattr(registers, "append_register_repair_changed", fails_once)
    assert (await run())["changed"] == 1
    progress = await books.progress()
    assert progress is not None
    assert [(card["id"], card["kinds"]) for card in progress["changed"]] == [("c0", ["terms"]), (str(CARDS["c1"]), ["private"])]

  async def test_leaves_the_trail_alone_when_a_run_changed_nothing(self, books: Company, run: Run) -> None:
    await books.consent()
    await books.customer()
    books.hydrate.answer = books.details()
    assert await run() == {"pending": 1, "worked": 1, "finished": 1, "changed": 0, "errors": 0}
    progress = await books.progress()
    assert progress is not None
    assert (progress["outcome"], progress["changed"], progress["counts"]) == ("done", [], {})

  async def test_puts_every_card_a_failed_run_changed_on_the_trail_the_partly_written_one_too_and_counts_the_attempt(self, books: Company, run: Run) -> None:
    await books.consent()
    for number in ("1", "2", "3"):
      await books.customer(f"c{number}", number=number)
    await books.refuse("customers", "UPDATE", f"OLD.id = '{CARDS['c2']}' AND NEW.default_payment_terms = 10")
    books.pages.answer = books.listing("1", "2", "3")
    books.hydrate.answer = books.details(Type="COMPANY", TermsOfPayment="10", Phone1="070-1")
    assert await run() == {"pending": 1, "worked": 1, "finished": 0, "changed": 3, "errors": 0}
    progress = await books.progress()
    assert progress is not None
    whole = {"resource": "customers", "kinds": ["filled", "terms"], "filled": ["phone"], "was": {"default_payment_terms": 30}}
    assert sorted(progress["changed"], key=lambda card: card["id"]) == [
      {**whole, "id": str(CARDS["c1"])},
      {"resource": "customers", "id": str(CARDS["c2"]), "kinds": ["filled"], "filled": ["phone"]},
      {**whole, "id": str(CARDS["c3"])},
    ]
    assert (progress["outcome"], progress["attempts"], progress["last_error"]) == (None, 1, "customers: statement timeout")
    assert progress["counts"] == {"filled": 3, "terms": 2}

  async def test_does_not_fail_the_run_when_one_companys_progress_cannot_be_saved(self, books: Company, run: Run, log: LogSpy) -> None:
    await books.consent()
    await books.customer()
    # The trail creates the row; the cursor's write names an outcome.
    await books.refuse("register_repair_progress", "INSERT OR UPDATE", "NEW.outcome IS NOT NULL")
    assert await run() == {"pending": 1, "worked": 1, "finished": 0, "changed": 0, "errors": 1}
    ((message, error, context),) = log.of("error")
    assert (message, context) == ("register repair could not save a company's progress", {"companyId": books.id, "provider": "fortnox"})
    assert "statement timeout" in str(error)

  async def test_says_so_once_when_it_gives_a_company_up_as_stuck(self, books: Company, run: Run, log: LogSpy, clock: Clock) -> None:
    await books.consent()
    await books.set_progress(attempts=2, next_key="customers:1")

    def endless(*_: Any) -> dict[str, Any]:
      # The listing never ends inside the run, the third run in a row.
      clock.ahead = 120_001
      return {"items": [fortnox_customer()], "nextPage": 2, "total": 9000}

    books.pages.answer = endless
    assert await run() == {"pending": 1, "worked": 1, "finished": 1, "changed": 0, "errors": 0}
    progress = await books.progress()
    assert progress is not None
    # Started first, with the whole run, and still out of time: a miss. The cursor stays.
    assert (progress["outcome"], progress["attempts"], progress["next_key"]) == ("stuck", 3, "customers:1")
    ((message, _, context),) = log.of("error")
    assert message == "register repair gave up on a company"
    assert context == {"companyId": books.id, "provider": "fortnox", "outcome": "stuck", "attempts": 3, "nextKey": "customers:1", "lastError": None}

  async def test_counts_a_run_that_read_nothing_past_its_cursor_and_moves_the_cursor_of_one_that_did(self, books: Company, run: Run) -> None:
    await books.consent()
    for number in ("1", "2"):
      await books.customer(f"c{number}", number=number)
    await books.set_progress(attempts=1, next_key="customers:1")
    books.pages.answer = books.listing("1", "2")
    books.hydrate.answer = lambda *args: HydratedParties(args[3], frozenset(), {"needed": 1, "abortedBy": "budget"})
    await run()
    progress = await books.progress()
    assert progress is not None
    assert (progress["outcome"], progress["attempts"], progress["next_key"]) == (None, 2, "customers:1")
    # From an earlier cursor the same run got somewhere.
    await books.session.execute(text("UPDATE register_repair_progress SET next_key = 'customers:0'"))
    await run()
    progress = await books.progress()
    assert progress is not None
    assert (progress["outcome"], progress["attempts"], progress["next_key"]) == (None, 0, "customers:1")

  @pytest.mark.parametrize("ending", ["archived", "migration_reset"])
  async def test_leaves_an_archived_company_and_a_migration_reset_source_alone(self, books: Company, run: Run, ending: str) -> None:
    await books.consent()
    await books.customer()
    if ending == "archived":
      await books.session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": books.company_id})
    else:
      await books.session.execute(
        text("""INSERT INTO company_migration_resets (source_company_id, replacement_company_id, reason, confirmation_snapshot, source_counts)
                VALUES (:c, :r, 'a reset made for this test', '{}', '{}')"""),
        {"c": books.company_id, "r": await insert_company(books.session, books.user_id)},
      )
    await run()
    progress = await books.progress()
    assert progress is not None
    assert progress["outcome"] == ending
    assert books.pages.calls == []


class TestSideBySide:
  @pytest.fixture
  def scratch_url(self, worker_id: str) -> Iterator[str]:
    with scratch_database(worker_id, "register_repair") as url:
      yield url

  @pytest_asyncio.fixture
  async def engine(self, scratch_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(scratch_url)
    yield engine
    await engine.dispose()

  async def test_works_several_companies_at_once_each_on_a_connection_of_its_own(self, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(registers, "AsyncSessionMaker", sessions)
    async with sessions() as session, session.begin():
      user = await insert_user(session)
      books = [Company(session, await insert_company(session, user), user, Fakes(monkeypatch)) for _ in range(6)]
      for n, company in enumerate(books, 1):
        await company.consent()
        await company.customer(f"c{n}")
    listed = asyncio.Event()

    async def page(_provider: str, _token: str, _company: Any, resource: str, _page: int) -> dict[str, Any]:
      # The first four are read at once: none gets its page before all four have asked.
      if len(books[-1].pages.calls) >= 4:
        listed.set()
      await asyncio.wait_for(listed.wait(), 5)
      return {"items": [fortnox_customer()] if resource == "customers" else [], "nextPage": None, "total": 1}

    books[-1].pages.answer = page
    async with sessions() as session:
      assert await run_register_repair(session, time.time() * 1000 + 120_000) == {"pending": 6, "worked": 6, "finished": 6, "changed": 6, "errors": 0}
      outcomes = (await session.execute(text("SELECT outcome, jsonb_array_length(changed) FROM register_repair_progress"))).all()
      assert [tuple(row) for row in outcomes] == [("done", 1)] * 6
      assert (await session.execute(text("SELECT count(*) FROM customers WHERE customer_type = 'individual'"))).scalar_one() == 6
