"""Port of src/lib/collections/__tests__/connection-service.test.ts: the connection's life against the fake provider in the migrated
database. The TS's reset of its in-memory store inside a case is a fresh company here."""

import json
import re
from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices import collections_connection_service as service
from api.invoices.collections_activation_form import SettingsPatchSchema
from api.invoices.collections_adapters.fake import FAKE_COLLECTIONS_FEATURES, FAKE_PROVIDER_PROFILE, FakeCollectionsAdapter, FakeCollectionsStore
from api.invoices.collections_connection import LOST_APPLICATION_AFTER_MS, is_lost_application, load_live_connection
from api.invoices.collections_connection_service import (
  ActivationValidationError,
  ConnectionActor,
  ConnectionServiceDeps,
  accept_terms,
  build_onboarding_request,
  connection_idempotency_key,
  end_connection,
  load_activation_context,
  record_consent,
  refresh_connection,
  start_signature,
  submit_onboarding,
  update_connection_settings,
)
from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_flags import read_collections_env
from api.invoices.collections_rows import Row, insert_row, read_rows
from api.mcp.connect_collections_contract import safe_parse_collections
from api.models.platform import CollectionCase
from api.models.user import User
from api.tests.fixtures.pg import insert_cash_account
from api.tests.invoicing.conftest import insert_invoice, upsert_settings
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 10, 4, 8, tzinfo=UTC)
NOW_TEXT = "2026-10-04T08:00:00+00:00"
ENTRY = {"provider": FAKE_PROVIDER_PROFILE, "features": FAKE_COLLECTIONS_FEATURES}
SIGN = {"redirect_url": "https://app.test/settings/collections?signed=1", "language": "sv"}
SIGN_NOW = {"sendToSigner": False, "signerEmail": None, "language": "sv"}
ENV = {"COLLECTIONS_ENABLED": "1", "COLLECTIONS_PILOT_COMPANIES": "*", "COLLECTIONS_FAKE_ADAPTER": "1", "NODE_ENV": "test"}
CONSENT = {"termsVersion": "fake-2026-10", "dpaVersion": None, "acceptTerms": True, "acceptDataSharing": True}


def _spied(name: str) -> Any:
  real = getattr(FakeCollectionsAdapter, name)

  async def call(self: "SpyAdapter", *args: Any) -> Any:
    self.calls.append((name, args[-1]))
    planned = self.next.pop(name, None)
    if isinstance(planned, Exception):
      raise planned
    return planned if planned is not None else await real(self, *args)

  return call


class SpyAdapter(FakeCollectionsAdapter):
  """The fake provider, with the calls it received and what its next answer to an operation is."""

  def __init__(self) -> None:
    super().__init__(now=lambda: NOW, store=FakeCollectionsStore())
    self.calls: list[tuple[str, Any]] = []
    self.next: dict[str, Any] = {}

  def sent(self, operation: str) -> list[Any]:
    return [request for name, request in self.calls if name == operation]

  connection = _spied("connection")
  onboard = _spied("onboard")
  accept_terms = _spied("accept_terms")
  start_signature = _spied("start_signature")
  cancel_onboarding = _spied("cancel_onboarding")
  update_settings = _spied("update_settings")
  disconnect = _spied("disconnect")


async def not_sandbox(_session: AsyncSession, _company_id: Any) -> bool:
  return False


@dataclass
class World:
  session: AsyncSession
  user: UUID
  company: UUID
  cash_account: str
  adapter: SpyAdapter = field(default_factory=SpyAdapter)

  def deps(self, **overrides: Any) -> ConnectionServiceDeps:
    async def provider(_route: Any) -> Any:
      return ENTRY

    values: dict[str, Any] = {
      "session": self.session,
      "company_id": str(self.company),
      "actor": ConnectionActor(user_id=str(self.user), name="Ada Admin", email="ada@test.se"),
      "env": read_collections_env(ENV),
      "adapter_for": lambda _route: self.adapter,
      "provider": provider,
      "is_sandbox": not_sandbox,
      "now": lambda: NOW,
      **overrides,
    }
    return ConnectionServiceDeps(**values)

  def body(self, *, company: dict[str, Any] | None = None, rules: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
      "company": {
        "name": "Test AB",
        "addressLine1": "Storgatan 1",
        "addressLine2": None,
        "postalCode": "111 22",
        "city": "Stockholm",
        "email": "faktura@test.se",
        "phone": None,
        "vatRegistered": True,
        "vatNumber": "SE556012579001",
        "payout": {"cashAccountId": self.cash_account, "kind": "bankgiro"},
        **(company or {}),
      },
      "kyc": {
        "businessDescription": "Konsulttjänster inom IT",
        "invoicesAbroad": False,
        "invoicesAbroadDescription": None,
        "pep": False,
        "pepDescription": None,
        "sanctions": False,
        "sanctionsDescription": None,
      },
      "rules": {
        "minimumAmount": 250,
        "defaultStartStep": "reminder",
        "reminderFeeTermsSince": "2025-01-01",
        "lateInterest": None,
        "ladderMode": "off",
        **(rules or {}),
      },
    }

  async def consent(self) -> Row:
    return await record_consent(self.deps(), CONSENT)

  async def submit(self) -> Row:
    return await submit_onboarding(self.deps(), self.body())

  async def live(self) -> Row:
    row = await load_live_connection(self.session, self.company)
    assert row is not None
    return row

  async def connections(self) -> list[Row]:
    return await read_rows(self.session, "SELECT * FROM collection_connections WHERE company_id = :c", c=self.company)

  async def seed_operations(self) -> None:
    for kind in ("collections_daily_batch", "create_invoice"):
      await self.session.execute(
        text("""INSERT INTO pending_operations (company_id, user_id, operation_type, status, title, params) VALUES (:c, :u, :kind, 'pending', 'x', '{}')"""),
        {"c": self.company, "u": self.user, "kind": kind},
      )

  async def operations(self) -> dict[str, tuple[str, Any]]:
    rows = await read_rows(self.session, "SELECT operation_type, status, result_data FROM pending_operations WHERE company_id = :c", c=self.company)
    return {r["operation_type"]: (r["status"], r["result_data"]) for r in rows}

  async def insert_case(self) -> tuple[str, str]:
    """An open collection case on an invoice of the company: (case, invoice). The database opens one only on an active connection."""
    await self.session.execute(
      text("UPDATE collection_connections SET state = 'active', sub_status = NULL, activated_at = now() WHERE company_id = :c AND state = 'connecting'"),
      {"c": self.company},
    )
    invoice = str(await insert_invoice(self.session, self.company, self.user, status="sent", invoice_number=f"F-{uuid4().hex[:6]}"))
    case = await insert_row(
      self.session,
      CollectionCase,
      {
        "company_id": str(self.company),
        "invoice_id": invoice,
        "connection_id": (await self.live())["id"],
        "origin": "handover",
        "start_step": "reminder",
        "submission_status": "registered",
        "provider_case_ref": f"ref-{uuid4()}",
        "stage": "reminder",
        "claim_amount": 1000,
        "bank_check": {"outcome": "pass"},
      },
    )
    return case["id"], invoice

  async def close_case(self, case_id: str) -> None:
    await self.session.execute(
      text("UPDATE collection_cases SET is_open = false, closed_at = now(), stage = 'closed_paid' WHERE id = CAST(:i AS uuid)"), {"i": case_id}
    )


async def new_world(session: AsyncSession, user: User, *, entity_type: str = "aktiebolag", org_number: str = "5560125790") -> World:
  company = await make_company(session, user, name="Test AB", entity_type=entity_type)
  await session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": org_number, "c": company})
  await upsert_settings(
    session,
    company,
    user.id,
    entity_type=entity_type,
    company_name="Test AB",
    org_number=org_number,
    address_line1="Storgatan 1",
    postal_code="111 22",
    city="Stockholm",
    email="faktura@test.se",
    vat_registered=True,
    vat_number="SE556012579001",
  )
  cash_account = await insert_cash_account(session, company, "1930", is_primary=True)
  await session.execute(
    text("UPDATE cash_accounts SET name = 'Företagskonto', bankgiro = '123-4567', clearing_number = '8327', account_number = '9 123 456 789' WHERE id = :a"),
    {"a": cash_account},
  )
  await session.execute(
    text("INSERT INTO invoice_payee_defaults (company_id, currency, cash_account_id) VALUES (:c, 'SEK', :a) ON CONFLICT DO NOTHING"),
    {"c": company, "a": cash_account},
  )
  await session.execute(
    text("""
      INSERT INTO profiles (id, full_name, email) VALUES (:u, 'Ada Admin', 'ada@test.se')
      ON CONFLICT (id) DO UPDATE SET full_name = EXCLUDED.full_name, email = EXCLUDED.email
    """),
    {"u": user.id},
  )
  return World(session, user.id, company, str(cash_account))


@pytest_asyncio.fixture
async def world(session: AsyncSession, user: User) -> World:
  return await new_world(session, user)


async def refused(call: Awaitable[Any], code: str) -> None:
  with pytest.raises(CollectionsError) as failure:
    await call
  assert failure.value.code == code


async def form_errors(call: Awaitable[Any]) -> dict[str, str]:
  with pytest.raises(ActivationValidationError) as failure:
    await call
  return dict(failure.value.errors)


def subset(row: Row, expected: dict[str, Any]) -> dict[str, Any]:
  return {key: row[key] for key in expected}


def assert_matches(row: Any, expected: dict[str, Any]) -> None:
  assert subset(row, expected) == expected


@pytest.mark.asyncio
class TestRecordConsent:
  async def test_creates_the_row_with_the_consent_and_calls_no_provider(self, world: World) -> None:
    row = await world.consent()
    assert world.adapter.calls == []
    assert_matches(
      row,
      {
        "company_id": str(world.company),
        "route": "fake",
        "provider_ref": "acme-inkasso",
        "display_name": "Acme Inkasso",
        "state": "connecting",
        "sub_status": "not_started",
        "catalogue_terms_version": "fake-2026-10",
        "dpa_version": None,
        "consented_by": str(world.user),
        "consented_at": NOW_TEXT,
        "user_id": str(world.user),
      },
    )

  async def test_starts_a_new_connection_with_automatic_booking_off_for_collected_payments_and_payouts(self, world: World) -> None:
    assert_matches(await world.consent(), {"auto_book_collected_payments": False, "auto_book_settlements": False})

  async def test_routes_a_real_company_to_connect_and_a_sandbox_to_the_fake(self, session: AsyncSession, user: User, world: World) -> None:
    env = read_collections_env({"COLLECTIONS_ENABLED": "1"})
    assert (await record_consent(world.deps(env=env), CONSENT))["route"] == "connect"

    async def sandbox(_session: AsyncSession, _company_id: Any) -> bool:
      return True

    other = await new_world(session, user)
    assert (await record_consent(other.deps(env=env, is_sandbox=sandbox), CONSENT))["route"] == "fake"

  async def test_refuses_a_second_live_connection_other_terms_a_missing_catalogue_and_a_provider_that_cannot_approve_steps(
    self, session: AsyncSession, user: User, world: World
  ) -> None:
    await world.consent()
    await refused(world.consent(), "COLLECTIONS_CONNECTION_EXISTS")

    async def no_catalogue(_route: Any) -> None:
      return None

    async def no_approval(_route: Any) -> Any:
      return {**ENTRY, "features": {**FAKE_COLLECTIONS_FEATURES, "stepApprovalAction": False}}

    other = await new_world(session, user)
    await refused(record_consent(other.deps(), {**CONSENT, "termsVersion": "older"}), "COLLECTIONS_TERMS_CHANGED")
    await refused(record_consent(other.deps(provider=no_catalogue), {**CONSENT, "termsVersion": "x"}), "COLLECTIONS_PROVIDER_UNAVAILABLE")
    await refused(record_consent(other.deps(provider=no_approval), CONSENT), "COLLECTIONS_DISABLED")
    await refused(record_consent(other.deps(adapter_for=lambda _route: None), CONSENT), "COLLECTIONS_UNAVAILABLE")

  async def test_answers_a_consent_that_lost_the_race_as_an_existing_connection(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.consent()

    async def nothing_yet(*_args: Any) -> None:
      return None

    monkeypatch.setattr(service, "load_live_connection", nothing_yet)
    await refused(world.consent(), "COLLECTIONS_CONNECTION_EXISTS")


@pytest.mark.asyncio
class TestTheActivationStepByStepAgainstTheFake:
  async def test_reaches_active_application_the_consented_terms_accepted_with_it_signature_status_read(self, world: World) -> None:
    await world.consent()
    submitted = await world.submit()
    # The provider asked for the very version consented to: accepted with that consent.
    [terms] = world.adapter.sent("accept_terms")
    assert_matches(terms, {"termsVersion": "fake-2026-10", "acceptedByName": "Ada Admin", "acceptedAt": "2026-10-04T08:00:00.000Z"})
    assert_matches(
      submitted,
      {
        "state": "connecting",
        "sub_status": "awaiting_signature",
        "terms_version": "fake-2026-10",
        "terms_accepted_by": str(world.user),
        "minimum_amount": 250,
        "reminder_fee_terms_since": "2025-01-01",
        "ladder_mode": "off",
        "payout_account": "1930",
        "submitted_at": NOW_TEXT,
        "health": "ok",
      },
    )
    assert submitted["connection_handle"]

    [request] = world.adapter.sent("onboard")
    assert_matches(
      request["creditor"],
      {
        "kind": "company",
        "orgNumber": "5560125790",
        "personalNumber": None,
        "vatNumber": "SE556012579001",
        "address": {"line1": "Storgatan 1", "line2": None, "postalCode": "11122", "city": "Stockholm", "countryCode": "SE"},
        "payout": {"kind": "bankgiro", "number": "1234567"},
      },
    )
    assert request["settings"] == {"approveBeforeLegalAction": True, "approveBeforeCollectionNotice": True, "minimumAmount": 250, "deliveryEnabled": False}
    assert_matches(request["consent"], {"termsVersion": "fake-2026-10", "consentedByName": "Ada Admin"})
    assert re.fullmatch(rf"{submitted['id']}:onboard:[0-9a-f]{{16}}", request["idempotencyKey"])

    signed = await start_signature(world.deps(), SIGN_NOW, **SIGN)
    assert signed["signUrl"] is None
    assert_matches(signed["connection"], {"state": "active", "sub_status": None, "activated_at": NOW_TEXT})

  async def test_leaves_another_terms_version_for_the_admin_to_accept_and_accepts_only_the_version_presented(self, world: World) -> None:
    async def older_catalogue(_route: Any) -> Any:
      return {**ENTRY, "provider": {**FAKE_PROVIDER_PROFILE, "termsVersion": "catalogue-v0"}}

    await record_consent(world.deps(provider=older_catalogue), {**CONSENT, "termsVersion": "catalogue-v0"})
    row = await world.submit()
    assert row["sub_status"] == "awaiting_terms"
    assert_matches(row["provider_terms"], {"version": "fake-2026-10", "accepted": False})
    assert world.adapter.sent("accept_terms") == []

    await refused(accept_terms(world.deps(), {"termsVersion": "catalogue-v0", "accept": True}), "COLLECTIONS_TERMS_CHANGED")
    accepted = await accept_terms(world.deps(), {"termsVersion": "fake-2026-10", "accept": True})
    assert_matches(accepted, {"sub_status": "awaiting_signature", "terms_version": "fake-2026-10", "terms_accepted_by": str(world.user)})

  async def test_refuses_a_step_out_of_order(self, world: World) -> None:
    await refused(world.submit(), "COLLECTIONS_CONNECTION_NOT_FOUND")
    await world.consent()
    await refused(accept_terms(world.deps(), {"termsVersion": "fake-2026-10", "accept": True}), "COLLECTIONS_CONNECTION_STEP")
    await refused(start_signature(world.deps(), SIGN_NOW, **SIGN), "COLLECTIONS_CONNECTION_STEP")
    await world.submit()
    await refused(world.submit(), "COLLECTIONS_CONNECTION_STEP")

  async def test_answers_the_form_errors_by_field_with_keys(self, world: World) -> None:
    await world.consent()
    body = world.body(
      company={"postalCode": "1234", "email": "nope", "vatNumber": "SE1"}, rules={"minimumAmount": 1.005, "reminderFeeTermsSince": "2027-01-01"}
    )
    assert await form_errors(submit_onboarding(world.deps(), body)) == {
      "company.postalCode": "invalid_postal_code",
      "company.email": "invalid_email",
      "company.vatNumber": "invalid_vat_number",
      "rules.minimumAmount": "invalid_amount",
      "rules.reminderFeeTermsSince": "date_in_future",
    }
    assert (await world.live())["submitted_at"] is None

  async def test_refuses_a_payout_account_that_is_not_one_of_the_companys_bank_accounts_with_that_number(self, world: World) -> None:
    await world.consent()
    body = world.body(company={"payout": {"cashAccountId": world.cash_account, "kind": "plusgiro"}})
    await refused(submit_onboarding(world.deps(), body), "COLLECTIONS_PAYOUT_ACCOUNT_INVALID")

  async def test_offers_the_reminder_batch_only_where_its_flag_is_on(self, world: World) -> None:
    await world.consent()
    body = world.body(rules={"ladderMode": "staged"})
    await refused(submit_onboarding(world.deps(), body), "COLLECTIONS_DISABLED")
    row = await submit_onboarding(world.deps(env=read_collections_env({**ENV, "COLLECTIONS_LADDER_ENABLED": "1"})), body)
    assert_matches(row, {"ladder_mode": "staged", "ladder_enabled_by": str(world.user), "ladder_enabled_at": NOW_TEXT})

  async def test_requires_the_reminder_choice_when_the_batch_is_offered(self, world: World) -> None:
    await world.consent()
    body = world.body(rules={"ladderMode": None})
    with_ladder = world.deps(env=read_collections_env({**ENV, "COLLECTIONS_LADDER_ENABLED": "1"}))
    assert await form_errors(submit_onboarding(with_ladder, body)) == {"rules.ladderMode": "required"}
    # Where the batch is not offered, no choice means "I send from each invoice".
    assert (await submit_onboarding(world.deps(), body))["ladder_mode"] == "off"


@pytest.mark.asyncio
class TestTheCreditorNumber:
  async def test_reads_through_the_one_reader_an_empty_company_copy_hides_nothing(self, session: AsyncSession, user: User) -> None:
    world = await new_world(session, user, org_number="556012-5790")
    await session.execute(text("UPDATE companies SET org_number = '' WHERE id = :c"), {"c": world.company})
    context = await load_activation_context(session, world.company)
    assert context.company.org_number == "5560125790"


@pytest.mark.asyncio
class TestASoleTrader:
  # 19500118-2046, on Skatteverket's published list of test personnummer: the firm's org number.
  async def test_onboards_the_firm_with_its_org_number_alone_without_asking_for_the_owners_personnummer(self, session: AsyncSession, user: User) -> None:
    world = await new_world(session, user, entity_type="enskild_firma", org_number="5001182046")
    context = await load_activation_context(session, world.company)
    assert (context.company.sole_trader, context.company.org_number) == (True, "5001182046")
    assert "ownerPersonalNumber" not in service.activation_view(context)["company"]
    await world.consent()
    await world.submit()
    # The provider (2026-10-07) onboards an enskild firma as a business with its organisationsnummer: nothing else about the owner is
    # asked or sent.
    [request] = world.adapter.sent("onboard")
    assert_matches(request["creditor"], {"kind": "sole_trader", "orgNumber": "5001182046", "personalNumber": None})
    assert "195001182046" not in json.dumps(request, default=str)
    assert safe_parse_collections("onboard", "request", request).success

  @pytest.mark.parametrize(
    ("stored", "org_number"),
    [
      # Test personnummer from Skatteverket's published list (open data "Testpersonnummer").
      ("5001182046", "5001182046"),
      ("500118-2046", "5001182046"),
      ("195001182046", "5001182046"),
      ("19500118-2046", "5001182046"),
      (" 500118 2046 ", "5001182046"),
      # A plus marks an owner aged 100 or more: the same ten digits (18900101-9802).
      ("900101+9802", "9001019802"),
    ],
  )
  async def test_onboards_as_a_business_with_the_ten_digit_org_number_whatever_form_the_company_stored_it_in(
    self, session: AsyncSession, user: User, stored: str, org_number: str
  ) -> None:
    world = await new_world(session, user, entity_type="enskild_firma", org_number=stored)
    context = await load_activation_context(session, world.company)
    assert (context.company.sole_trader, context.company.org_number) == (True, org_number)
    await world.consent()
    await world.submit()
    [request] = world.adapter.sent("onboard")
    assert_matches(request["creditor"], {"kind": "sole_trader", "orgNumber": org_number, "personalNumber": None})


@pytest.mark.asyncio
class TestFailuresAtTheProvider:
  async def test_keeps_a_timed_out_application_submitted_for_the_status_poll_and_lets_a_refused_one_be_corrected(
    self, session: AsyncSession, user: User, world: World
  ) -> None:
    await world.consent()
    world.adapter.next["onboard"] = CollectionsError("timeout", code="CONNECTOR_UNREACHABLE", retryable=True)
    await refused(world.submit(), "CONNECTOR_UNREACHABLE")
    assert_matches(
      await world.live(),
      {
        "submitted_at": NOW_TEXT,
        "health": "degraded",
        "health_cause": "CONNECTOR_UNREACHABLE",
        "health_action": "retry_later",
        "failures_in_row": 1,
      },
    )

    other = await new_world(session, user)
    await other.consent()
    other.adapter.next["onboard"] = CollectionsError("bad", code="CONNECTOR_REQUEST_INVALID", retryable=False)
    await refused(other.submit(), "CONNECTOR_REQUEST_INVALID")
    assert_matches(await other.live(), {"submitted_at": None, "health": "action_required", "health_action": "contact_support"})
    # Corrected and sent again: a new body is a new request.
    row = await submit_onboarding(other.deps(), other.body(rules={"minimumAmount": 300}))
    assert row["sub_status"] == "awaiting_signature"
    first, second = other.adapter.sent("onboard")
    assert first["idempotencyKey"] != second["idempotencyKey"]

  async def test_hands_a_lost_application_back_a_timed_out_send_the_provider_still_does_not_hold_ten_minutes_on(self, world: World) -> None:
    await world.consent()
    world.adapter.next["onboard"] = CollectionsError("timeout", code="CONNECTOR_UPSTREAM_ERROR", retryable=True)
    await refused(world.submit(), "CONNECTOR_UPSTREAM_ERROR")

    # Inside the send's deadlines the read follows it as submitted.
    row = await refresh_connection(world.deps(now=lambda: NOW + timedelta(minutes=5)))
    assert_matches(row, {"submitted_at": NOW_TEXT, "sub_status": "not_started"})

    row = await refresh_connection(world.deps(now=lambda: NOW + timedelta(milliseconds=LOST_APPLICATION_AFTER_MS)))
    assert_matches(
      row,
      {
        "state": "connecting",
        "sub_status": "not_started",
        "submitted_at": None,
        "health": "degraded",
        "health_cause": "COLLECTIONS_APPLICATION_NOT_RECEIVED",
        "health_action": "retry_later",
        "user_id": None,
      },
    )

    # Sent again, it goes through and the reason is gone.
    assert_matches(await world.submit(), {"sub_status": "awaiting_signature", "health": "ok", "health_cause": None})

  async def test_takes_an_application_for_lost_only_when_nobody_holds_it_past_the_deadlines(self) -> None:
    sent = {"submitted_at": NOW_TEXT, "connection_handle": None}
    nothing = {"state": "connecting", "subStatus": "not_started", "connectionHandle": None}
    due = NOW + timedelta(milliseconds=LOST_APPLICATION_AFTER_MS)
    assert is_lost_application(sent, nothing, due) is True
    assert is_lost_application(sent, nothing, due - timedelta(milliseconds=1)) is False
    assert is_lost_application({**sent, "submitted_at": None}, nothing, due) is False
    assert is_lost_application({**sent, "connection_handle": "h"}, nothing, due) is False
    assert is_lost_application(sent, {**nothing, "connectionHandle": "h"}, due) is False
    assert is_lost_application(sent, {**nothing, "subStatus": "awaiting_terms"}, due) is False

  async def test_never_lets_the_provider_end_a_connection_a_vanished_one_asks_a_person_to_look(self, world: World) -> None:
    await world.consent()
    await world.submit()
    world.adapter.next["connection"] = {
      "state": "disconnected",
      "subStatus": None,
      "providerStatus": "gone",
      "connectionHandle": None,
      "terms": None,
      "signers": [],
      "settings": None,
      "updatedAt": NOW_TEXT,
    }
    row = await refresh_connection(world.deps())
    assert_matches(row, {"state": "connecting", "sub_status": "awaiting_signature", "health": "action_required", "health_cause": "PROVIDER_DISCONNECTED"})
    assert row["connection_handle"]

  async def test_stores_a_status_read_as_the_system_whoever_asked_for_it(self, world: World) -> None:
    await world.consent()
    await world.submit()
    await refresh_connection(world.deps())
    assert (await world.live())["user_id"] is None


@pytest.mark.asyncio
class TestEndingAConnection:
  async def test_cancels_an_activation_at_the_provider_then_locally(self, world: World) -> None:
    first = await world.consent()
    # Nothing reached the provider yet: ended locally only.
    ended = await end_connection(world.deps(), "cancel")
    assert world.adapter.calls == []
    assert_matches(ended, {"state": "disconnected", "sub_status": None, "ended_by": str(world.user), "ended_at": NOW_TEXT})

    second = await world.consent()
    await world.submit()
    await end_connection(world.deps(), "cancel")
    assert world.adapter.sent("cancel_onboarding") == [{"idempotencyKey": f"{second['id']}:cancel"}]
    assert first["id"] != second["id"]

  async def test_starts_over_after_a_cancel_a_new_row_a_new_consent_the_same_company_at_the_provider(self, world: World) -> None:
    first = await world.consent()
    await world.submit()
    await end_connection(world.deps(), "cancel")
    second = await world.consent()
    assert second["id"] != first["id"]
    assert_matches(second, {"state": "connecting", "sub_status": "not_started", "connection_handle": None})
    assert (await world.submit())["sub_status"] == "awaiting_signature"
    assert sorted(r["state"] for r in await world.connections()) == ["connecting", "disconnected"]

  async def test_refuses_to_cancel_an_active_connection_and_to_disconnect_with_open_work(self, world: World) -> None:
    await world.consent()
    await world.submit()
    await start_signature(world.deps(), SIGN_NOW, **SIGN)
    await refused(end_connection(world.deps(), "cancel"), "COLLECTIONS_CONNECTION_STEP")
    case_id, _ = await world.insert_case()
    await refused(end_connection(world.deps(), "disconnect"), "COLLECTIONS_DISCONNECT_BLOCKED")
    assert world.adapter.sent("disconnect") == []
    await world.close_case(case_id)
    # A batch of new handovers only (no open case) does not hold the disconnect back.
    await world.seed_operations()
    assert (await end_connection(world.deps(), "disconnect"))["state"] == "disconnected"
    assert len(world.adapter.sent("disconnect")) == 1
    # It can no longer be approved, so it is withdrawn rather than left in Att göra.
    assert await world.operations() == {
      "collections_daily_batch": ("rejected", {"auto_rejected": True, "reason": "connection_ended"}),
      "create_invoice": ("pending", None),
    }

  async def test_words_the_databases_own_refusal_when_work_opened_while_the_provider_was_told(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.consent()
    await world.insert_case()

    async def none_open(*_args: Any) -> Any:
      return {"openCases": 0, "unbookedCollectedPayments": 0, "unbookedSettlements": 0}

    monkeypatch.setattr(service, "load_collection_obligations", none_open)
    await refused(end_connection(world.deps(), "disconnect"), "COLLECTIONS_DISCONNECT_BLOCKED")
    assert (await world.live())["state"] == "active"

  async def test_cancels_locally_when_this_installation_can_no_longer_reach_the_provider_but_never_disconnects_blind(self, world: World) -> None:
    await world.consent()
    await world.submit()
    unreachable = world.deps(adapter_for=lambda _route: None)
    await refused(end_connection(unreachable, "disconnect"), "COLLECTIONS_UNAVAILABLE")
    assert (await end_connection(unreachable, "cancel"))["state"] == "disconnected"


@pytest.mark.asyncio
class TestSettings:
  async def test_tells_the_provider_only_what_it_holds_with_both_approvals_locked_on(self, world: World) -> None:
    await world.consent()
    await world.submit()

    local = await update_connection_settings(world.deps(), {"defaultStartStep": "collection", "lateInterest": {"percent": 12, "agreedSince": "2025-06-01"}})
    assert world.adapter.sent("update_settings") == []
    assert_matches(local, {"default_start_step": "collection", "late_interest_percent": 12, "late_interest_agreed_since": "2025-06-01"})

    sent = await update_connection_settings(world.deps(), {"minimumAmount": 500})
    [update] = world.adapter.sent("update_settings")
    assert_matches(update, {"approveBeforeLegalAction": True, "approveBeforeCollectionNotice": True, "minimumAmount": 500, "deliveryEnabled": False})
    assert sent["minimum_amount"] == 500

    await update_connection_settings(world.deps(), {"lateInterest": None, "reminderFeeTermsSince": None})
    assert_matches(await world.live(), {"late_interest_percent": None, "late_interest_agreed_since": None, "reminder_fee_terms_since": None})

  async def test_leaves_a_key_the_request_body_did_not_carry_as_it_is(self, world: World) -> None:
    await world.consent()
    await world.submit()
    await update_connection_settings(world.deps(), SettingsPatchSchema.model_validate({"lateInterest": {"percent": 8, "agreedSince": "2025-06-01"}}))
    await update_connection_settings(world.deps(), SettingsPatchSchema.model_validate({"ladderDaysAfterDue": 20}))
    assert_matches(
      await world.live(),
      {"late_interest_percent": 8, "late_interest_agreed_since": "2025-06-01", "reminder_fee_terms_since": "2025-01-01", "ladder_days_after_due": 20},
    )

  async def test_tells_the_provider_again_when_a_setting_goes_back_and_forth_no_key_of_an_earlier_change_is_reused(
    self, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await world.consent()
    await world.submit()
    versions = iter(range(10))

    # Each change is a request, so a transaction, of its own; the test's one transaction would stamp them all alike.
    async def load(session: AsyncSession, company_id: Any) -> Row | None:
      row = await load_live_connection(session, company_id)
      return {**row, "updated_at": f"2026-10-04T09:0{next(versions)}:00+00:00"} if row else None

    monkeypatch.setattr(service, "load_live_connection", load)
    for minimum_amount in (500, 250, 500):
      await update_connection_settings(world.deps(), {"minimumAmount": minimum_amount})
    updates = world.adapter.sent("update_settings")
    assert len(updates) == 3
    assert len({u["idempotencyKey"] for u in updates}) == 3
    assert updates[2]["minimumAmount"] == 500
    assert (await world.live())["minimum_amount"] == 500

  async def test_records_who_chose_the_daily_batch_and_turning_it_off_withdraws_the_batch_waiting_for_approval(self, world: World) -> None:
    await world.consent()
    await world.submit()
    staged = await update_connection_settings(world.deps(), {"ladderMode": "staged", "ladderDaysAfterDue": 14})
    assert_matches(staged, {"ladder_mode": "staged", "ladder_days_after_due": 14, "ladder_enabled_by": str(world.user), "ladder_enabled_at": NOW_TEXT})
    assert world.adapter.sent("update_settings") == []

    await world.seed_operations()
    off = await update_connection_settings(world.deps(), {"ladderMode": "off"})
    assert_matches(off, {"ladder_mode": "off", "ladder_enabled_by": None, "ladder_enabled_at": None})
    assert await world.operations() == {
      "collections_daily_batch": ("rejected", {"auto_rejected": True, "reason": "ladder_off"}),
      "create_invoice": ("pending", None),
    }

  async def test_refuses_a_date_in_the_future_and_an_interest_rate_out_of_range(self, world: World) -> None:
    await world.consent()
    patch = {"reminderFeeTermsSince": "2030-01-01", "lateInterest": {"percent": 0, "agreedSince": "2025-01-01"}}
    assert await form_errors(update_connection_settings(world.deps(), patch)) == {
      "reminderFeeTermsSince": "date_in_future",
      "lateInterestPercent": "invalid_percent",
    }


@pytest.mark.asyncio
class TestBookingSettings:
  async def test_keeps_the_accounts_and_the_automatic_booking_in_the_ledger_never_tells_the_provider(self, world: World) -> None:
    await world.consent()
    await world.submit()
    row = await update_connection_settings(
      world.deps(), {"clearingAccount": "1680", "payoutAccount": "1940", "autoBookCollectedPayments": True, "autoBookSettlements": True}
    )
    assert world.adapter.sent("update_settings") == []
    expected = {"clearing_account": "1680", "payout_account": "1940", "auto_book_collected_payments": True, "auto_book_settlements": True}
    assert_matches(row, expected)
    assert (await world.live())["user_id"] == str(world.user)

    await update_connection_settings(world.deps(), {"autoBookSettlements": False})
    assert_matches(await world.live(), {**expected, "auto_book_settlements": False})

  async def test_refuses_a_clearing_account_outside_the_receivables_a_payout_account_that_is_no_bank_account_and_an_account_the_chart_cannot_hold(
    self, world: World
  ) -> None:
    await world.consent()

    async def errors_of(patch: dict[str, Any]) -> dict[str, str]:
      return await form_errors(update_connection_settings(world.deps(), patch))

    assert await errors_of({"clearingAccount": "1930", "payoutAccount": "1689"}) == {
      "clearingAccount": "invalid_clearing_account",
      "payoutAccount": "invalid_payout_account",
    }
    assert await errors_of({"clearingAccount": "3010"}) == {"clearingAccount": "invalid_clearing_account"}
    assert await errors_of({"clearingAccount": "16890"}) == {"clearingAccount": "invalid_clearing_account"}
    assert await errors_of({"clearingAccount": "1001"}) == {"clearingAccount": "account_not_in_chart"}
    assert_matches(await world.live(), {"clearing_account": "1689", "payout_account": "1930"})

  async def test_keeps_the_clearing_account_while_collected_payments_booked_on_it_wait_for_their_payout(
    self, session: AsyncSession, user: User, world: World
  ) -> None:
    async def collected(w: World, *, status: str, settled: bool = False) -> None:
      case_id, invoice_id = await w.insert_case()
      settlement = None
      if settled:
        settlement = (
          await session.execute(
            text("""
              INSERT INTO collection_settlements (company_id, connection_id, provider_settlement_ref, payment_date, amount, currency, provider_status_ok)
              VALUES (:c, CAST(:conn AS uuid), 's-1', '2026-10-01', 1000, 'SEK', true) RETURNING id
            """),
            {"c": w.company, "conn": (await w.live())["id"]},
          )
        ).scalar_one()
      booked = status == "booked"
      await session.execute(
        text("""
          INSERT INTO collection_collected_payments
            (company_id, case_id, invoice_id, provider_payment_ref, paid_at, capital_paid, status, booked_at, invoice_payment_id, settlement_id)
          VALUES (:c, CAST(:case AS uuid), CAST(:i AS uuid), :ref, '2026-09-27', 1000, :status, CASE WHEN :booked THEN now() END, :payment, :s)
        """),
        {
          "c": w.company,
          "case": case_id,
          "i": invoice_id,
          "ref": f"pay-{uuid4()}",
          "status": status,
          "booked": booked,
          "payment": uuid4() if booked else None,
          "s": settlement,
        },
      )

    other = await new_world(session, user)
    await other.consent()
    await collected(other, status="booked")
    await world.consent()
    await collected(world, status="booked", settled=True)
    await collected(world, status="pending")
    # Nothing waits on 1689: the change goes through.
    await update_connection_settings(world.deps(), {"clearingAccount": "1680"})
    assert (await world.live())["clearing_account"] == "1680"

    await collected(world, status="booked")
    assert await form_errors(update_connection_settings(world.deps(), {"clearingAccount": "1689"})) == {"clearingAccount": "clearing_account_in_use"}
    assert (await world.live())["clearing_account"] == "1680"
    # The same account, the payout account and the automatic booking stay changeable.
    await update_connection_settings(world.deps(), {"clearingAccount": "1680", "payoutAccount": "1940", "autoBookSettlements": True})
    assert_matches(await world.live(), {"clearing_account": "1680", "payout_account": "1940", "auto_book_settlements": True})


@pytest.mark.asyncio
class TestIdempotencyKeys:
  async def test_are_the_row_id_and_operation_plus_a_digest_of_the_body_where_content_may_change(self) -> None:
    assert connection_idempotency_key("row", "cancel") == "row:cancel"
    key = connection_idempotency_key("row", "settings", {"b": 1, "a": 2})
    assert key == connection_idempotency_key("row", "settings", {"a": 2, "b": 1})
    assert key != connection_idempotency_key("row", "settings", {"a": 3, "b": 1})
    # sha256('{"a":2,"b":1}'), as the TS's stableJson writes it.
    assert key == "row:settings:d3626ac30a87e6f7"
    assert len(key) <= 128

  async def test_builds_the_same_application_request_for_the_same_form(self, world: World) -> None:
    row = await world.consent()
    context = await load_activation_context(world.session, world.company)

    def build() -> dict[str, Any]:
      request, _ = build_onboarding_request(row=row, body=world.body(), context=context, consented_by_name="Ada Admin", require_ladder_choice=True, now=NOW)
      return request

    assert build() == build()
