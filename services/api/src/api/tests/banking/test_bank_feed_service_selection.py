"""Port of src/lib/bank-feed/__tests__/service.test.ts (78 cases), second half: restarting a consent, the PSU-ID it keeps,
choosing the accounts, disconnecting and Nordea's logon id (api.transactions.bank_feed_service). The first half is
test_bank_feed_service.py."""

import asyncio
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.common.db import current_db_context
from api.models.user import User
from api.tests.banking.bank_feed_service_world import (
  ACCOUNTS,
  BANK,
  CHALLENGE,
  CREATED,
  IBAN,
  NOW,
  ORIGIN,
  OTHER,
  OWNER,
  PRIVATE_IBAN,
  SIGNER,
  STARTED,
  STARTED_2,
  World,
  progress,
  quota,
  redirect_started,
  stored,
  valid,
)
from api.tests.banking.conftest import insert_cash_account, insert_transaction, refuse
from api.tests.banking.pg_world import subset
from api.transactions import bank_feed_service as service
from api.transactions import service as transactions_service
from api.transactions.bank_feed_errors import BankFeedRefusedError, ConsentOverError, ProviderUnavailableError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

TYPED = "199002092386"
CO_SIGNER = {**SIGNER, "personalNumber": "900209-2386"}
CREATED_2 = {**CREATED, "consentId": "consent-2"}


@pytest_asyncio.fixture
async def world(session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> World:
  return await World.create(session, user, company, monkeypatch)


def refusal(provider_code: str | None) -> BankFeedRefusedError:
  message = "Connector ais.startConsentSigning: The bank or the bank reading provider refused the request"
  return BankFeedRefusedError(message, code="CONNECTOR_AIS_REFUSED", status=422, provider_code=provider_code)


def failed(code: str = "UNEXPECTED_ERROR", **attempt: Any) -> dict[str, Any]:
  return {"consent_attempt": {"method": "qr", "state": "failed", "failure_code": code, **attempt}}


def partly_signed(**attempt: Any) -> dict[str, Any]:
  return {
    "consent_attempt": {
      "method": "qr",
      "state": "partially_authorised",
      "sca_status": "finalised",
      "started_at": "2026-10-10T09:00:00Z",
      **attempt,
    }
  }


async def restart(world: World, **over: Any) -> Any:
  return await service.restart_bank_feed_consent(world.ctx, {"connectionId": world.connection_id, "now": NOW, **over})


@pytest.mark.asyncio
class TestRestart:
  async def test_restarts_a_redirect_attempt_on_the_banks_page_and_refuses_one_that_cannot_come_back(self, world: World) -> None:
    connect = world.use(start_consent_signing=redirect_started("https://bank.example/sign-2", "auth-r2"))
    attempt = failed("SIGNING_SESSION_PSU_CANCELLED", method="redirect", return_to="banking")
    connection = await world.add(**attempt)
    outcome = await restart(world, returnOrigin=ORIGIN)
    assert outcome.data["connection_id"] == connection
    assert subset(outcome.data["attempt"], {"authorisation_id": "auth-r2", "method": "redirect", "state": "pending"})
    assert outcome.data["attempt"]["challenge"]["redirectUrl"] == "https://bank.example/sign-2"
    assert subset(
      connect.of("start_consent_signing")[0],
      {"method": "redirect", "returnUrl": f"{ORIGIN}/settings/banking?bank_connect={connection}", "returnState": connection},
    )
    row = await world.row()
    assert row["authorization_id"] == "auth-r2"
    assert subset(row["consent_attempt"], {"method": "redirect", "state": "pending", "return_to": "banking"})

    # The restart may name another page; the body's wins over the row's.
    await world.add(**attempt)
    await restart(world, returnTo="onboarding", returnOrigin=ORIGIN)
    assert connect.of("start_consent_signing")[-1]["returnUrl"] == f"{ORIGIN}/onboarding/books?station=bank&bank_connect={connection}"

    await world.add(**attempt)
    bare = await restart(world)
    assert (bare.code, bare.details["field"]) == ("VALIDATION_ERROR", "return_to")

  async def test_starts_a_new_authorisation_for_the_same_consent_and_a_new_consent_when_the_first_is_over(self, world: World) -> None:
    connect = world.use(start_consent_signing=[ConsentOverError("over"), STARTED_2])
    await world.add(**failed("SIGNING_SESSION_EXPIRED", method="same_device"))
    outcome = await restart(world)
    assert subset(outcome.data["attempt"], {"authorisation_id": "auth-2", "method": "same_device", "state": "pending", "step": None})
    assert len(connect.of("create_consent")) == 1
    row = await world.row()
    assert row["session_id"] == "consent-1"
    assert row["consent_expires"].isoformat() == "2027-04-10T21:59:59+00:00"
    assert subset(connect.of("start_consent_signing")[-1], {"consentId": "consent-1", "method": "same_device"})

  async def test_a_renewal_created_anew_names_the_renewed_rows_live_consent_with_the_number_it_was_created_with(self, world: World) -> None:
    connect = world.use(start_consent_signing=[ConsentOverError("over"), STARTED_2])
    old = await world.add(str(uuid4()), status="active", session_id="consent-0")
    await world.created_with(old, OTHER)
    renewal = failed("SIGNING_SESSION_EXPIRED", renews_connection_id=old)
    await world.add(**renewal)
    assert (await restart(world)).ok
    created = connect.of("create_consent")
    assert len(created) == 1
    assert subset(created[0], {"replacesConsentId": "consent-0", "replacedPersonalNumber": OTHER})
    assert connect.revoked == []
    row = await world.row()
    assert (row["session_id"], row["consent_attempt"]["renews_connection_id"]) == ("consent-1", old)

    # The renewed row lost its consent meanwhile (revoked): a plain creation.
    await world.session.execute(text("UPDATE bank_connections SET status = 'revoked' WHERE id = :id"), {"id": old})
    plain = world.use(start_consent_signing=[ConsentOverError("over"), STARTED_2])
    await world.add(**renewal)
    assert (await restart(world)).ok
    assert "replacesConsentId" not in plain.of("create_consent")[0]

  async def test_sveas_second_consent_created_anew_names_the_listing_consent_again_or_gets_it_ended_first(self, world: World) -> None:
    connect = world.use(start_consent_signing=[ConsentOverError("over"), STARTED_2], create_consent=[quota(), {**CREATED, "consentId": "consent-3"}])
    selection = {"listing_only": False, "accounts": [{"uid": "ACC003", "enabled": True, "ledger_account": "1930"}]}
    await world.add(
      bic="SVEASESS",
      session_id="consent-2",
      accounts_data=[stored(name="Företagskonto")],
      consent_attempt={"method": "qr", "state": "failed", "listing_only": False, "listing_consent_id": "consent-1", "selection": selection},
    )
    assert (await restart(world)).ok
    first, second = connect.of("create_consent")
    assert subset(first, {"replacesConsentId": "consent-1", "accounts": [{"iban": IBAN}]})
    assert "replacesConsentId" not in second
    assert connect.revoked == ["consent-1"]
    assert (await world.row())["session_id"] == "consent-3"

  async def test_lets_a_second_signatory_sign_a_partially_authorised_consent_with_their_personnummer(self, world: World) -> None:
    connect = world.use(start_consent_signing={**STARTED, "providerAuthorisationId": "auth-2"})
    await world.signer_on_file(None)
    await world.add(**partly_signed())
    outcome = await restart(world, method="qr", signer=CO_SIGNER)
    assert subset(outcome.data["attempt"], {"authorisation_id": "auth-2", "method": "qr", "state": "pending", "step": "identify"})
    assert connect.of("create_consent") == []
    signing = connect.of("start_consent_signing")[0]
    assert subset(signing, {"consentId": "consent-1", "method": "qr"})
    assert signing["party"]["personalNumber"] == TYPED
    row = await world.row()
    assert (row["authorization_id"], row["consent_attempt"]["state"]) == ("auth-2", "pending")

  async def test_a_consent_first_signed_on_the_banks_page_is_co_signed_there_whatever_the_co_signers_screen_asked_for(self, world: World) -> None:
    # The consent was created for the bank's page (consent_party_for); the co-signer's screen offers BankID here at a bank that
    # signs both ways.
    connect = world.use(start_consent_signing=redirect_started("https://bank.example/co-sign", "auth-co"))
    await world.signer_on_file(None)
    joint = partly_signed(method="redirect", return_to="connections")
    connection = await world.add(**joint)
    outcome = await restart(world, method="qr", signer=CO_SIGNER, returnOrigin=ORIGIN)
    assert outcome.data["attempt"]["method"] == "redirect"
    assert outcome.data["attempt"]["challenge"]["redirectUrl"] == "https://bank.example/co-sign"
    assert subset(
      connect.of("start_consent_signing")[0],
      {"consentId": "consent-1", "method": "redirect", "returnUrl": f"{ORIGIN}/settings/connections?bank_connect={connection}"},
    )
    assert connect.of("create_consent") == []

    # Nowhere to come back to: the asked-for method stands, as after an imposed page.
    qr = world.use(start_consent_signing=STARTED_2)
    await world.add(**joint)
    await restart(world, method="qr", signer=CO_SIGNER)
    assert subset(qr.of("start_consent_signing")[0], {"consentId": "consent-1", "method": "qr"})

  async def test_after_the_bank_imposed_its_own_page_a_restart_that_knows_where_to_come_back_goes_there(self, world: World) -> None:
    connect = world.use(start_consent_signing=redirect_started("https://bank.example/sign-3", "auth-r3"))
    connection = await world.add(**failed("SCA_REDIRECT_UNSUPPORTED"))
    outcome = await restart(world, method="qr", returnTo="connections", returnOrigin=ORIGIN)
    assert subset(outcome.data["attempt"], {"method": "redirect", "state": "pending"})
    assert outcome.data["attempt"]["challenge"]["redirectUrl"] == "https://bank.example/sign-3"
    assert subset(connect.of("start_consent_signing")[0], {"method": "redirect", "returnUrl": f"{ORIGIN}/settings/connections?bank_connect={connection}"})

    # Without a return page the asked-for method stands (and the bank may impose its page again).
    world.use(start_consent_signing=STARTED_2)
    await world.add(**failed("SCA_REDIRECT_UNSUPPORTED"))
    assert (await restart(world, method="qr")).data["attempt"]["method"] == "qr"

  async def test_refuses_a_connection_that_is_not_pending(self, world: World) -> None:
    world.use()
    await world.add(status="active")
    assert (await restart(world)).code == "BANK_CONSENT_CHANGED"


@pytest.mark.asyncio
class TestRestartRefusedByTheBank:
  """What the banks answered in production: FORMAT_ERROR "Cannot create consent authorisation when consentStatus is Rejected"
  (2026-11-02) and UNEXPECTED_ERROR "A consent authorisation already exist for consent ..." (2026-11-09). Both ended in the
  generic line, on every Försök igen."""

  @pytest.mark.parametrize("provider_code", ["FORMAT_ERROR", "UNEXPECTED_ERROR", None])
  async def test_a_refusal_with_no_reason_for_the_person_ends_that_consent_and_goes_on_with_a_new_one(self, world: World, provider_code: str | None) -> None:
    connect = world.use(start_consent_signing=[refusal(provider_code), STARTED_2], create_consent=CREATED_2)
    await world.add(**failed())
    outcome = await restart(world)
    assert subset(outcome.data["attempt"], {"authorisation_id": "auth-2", "method": "qr", "state": "pending"})
    assert connect.revoked == ["consent-1"]
    assert len(connect.of("create_consent")) == 1
    assert (await world.row())["session_id"] == "consent-2"
    signings = connect.of("start_consent_signing")
    assert len(signings) == 2
    assert subset(signings[1], {"consentId": "consent-2", "method": "qr"})

  async def test_the_new_consent_is_created_for_the_banks_page_when_the_restart_signs_there(self, world: World) -> None:
    connect = world.use(start_consent_signing=[refusal("FORMAT_ERROR"), redirect_started("https://bank.example/sign-4", "auth-r4")], create_consent=CREATED_2)
    await world.add(**failed(method="redirect", return_to="banking"))
    assert (await restart(world, returnOrigin=ORIGIN)).data["attempt"]["method"] == "redirect"
    assert connect.of("create_consent")[0]["party"]["redirectPreferred"] is True

  async def test_a_refusal_that_tells_the_person_what_to_do_stands(self, world: World) -> None:
    connect = world.use(start_consent_signing=refusal("AUTHENTICATION_SESSION_ONGOING"))
    await world.add(**failed())
    outcome = await restart(world)
    assert (outcome.code, outcome.details["provider_code"]) == ("BANK_PROVIDER_REFUSED", "AUTHENTICATION_SESSION_ONGOING")
    assert "inloggningssession" in (outcome.message_sv or "")
    assert connect.order() == ["start_consent_signing"]

  async def test_a_refusal_over_the_missing_office_is_said_as_that_and_no_new_consent_is_created_for_it(self, world: World) -> None:
    connect = world.use(start_consent_signing=refusal("AFFILIATED_ASPSP_ID_MISSING"))
    await world.add(**failed())
    outcome = await restart(world)
    assert (outcome.code, outcome.details["provider_code"]) == ("BANK_PROVIDER_REFUSED", "AFFILIATED_ASPSP_ID_MISSING")
    assert "vilket kontor" in (outcome.message_sv or "")
    assert connect.of("create_consent") == []

  async def test_a_bank_that_does_not_answer_is_not_a_refusal(self, world: World) -> None:
    connect = world.use(start_consent_signing=ProviderUnavailableError("timeout", code="CONNECTOR_AIS_PROVIDER_FAILED", status=502, provider_code="TIMEOUT"))
    await world.add(**failed())
    assert (await restart(world)).code == "BANK_PROVIDER_UNAVAILABLE"
    assert connect.order() == ["start_consent_signing"]

  async def test_a_co_signers_refusal_stands_the_partly_signed_consent_is_never_replaced(self, world: World) -> None:
    connect = world.use(start_consent_signing=refusal("FORMAT_ERROR"))
    await world.add(**partly_signed())
    outcome = await restart(world, method="qr", signer=CO_SIGNER)
    assert (outcome.code, outcome.details["provider_code"]) == ("BANK_PROVIDER_REFUSED", "FORMAT_ERROR")
    assert connect.order() == ["start_consent_signing"]

  async def test_when_connect_did_not_answer_the_ending_of_the_refused_consent_the_refusal_stands(self, world: World) -> None:
    # A new consent refused over that place would end the live consent a renewal replaces (_create_consent_replacing's release).
    connect = world.use(start_consent_signing=refusal("FORMAT_ERROR"), revoke_consent=ProviderUnavailableError("down", code="CONNECTOR_UNREACHABLE"))
    await world.add(**failed())
    before = await world.row()
    outcome = await restart(world)
    assert (outcome.code, outcome.details["provider_code"]) == ("BANK_PROVIDER_REFUSED", "FORMAT_ERROR")
    assert connect.of("create_consent") == []
    assert await world.row() == before

  async def test_a_bank_that_refuses_the_ending_has_still_freed_the_place_at_connect(self, world: World) -> None:
    connect = world.use(start_consent_signing=[refusal("FORMAT_ERROR"), STARTED_2], revoke_consent=refusal("CONSENT_INVALID"), create_consent=CREATED_2)
    await world.add(**failed())
    assert (await restart(world)).ok
    assert connect.of("start_consent_signing")[-1]["consentId"] == "consent-2"

  async def test_a_new_consent_that_cannot_be_created_leaves_the_row_and_the_next_forsok_igen_creates_one(self, world: World) -> None:
    world.use(start_consent_signing=refusal("FORMAT_ERROR"), create_consent=ProviderUnavailableError("down", code="CONNECTOR_AIS_PROVIDER_FAILED", status=502))
    await world.add(**failed())
    before = await world.row()
    assert (await restart(world)).code == "BANK_PROVIDER_UNAVAILABLE"
    assert await world.row() == before

    # Connect no longer holds the ended consent: 404 CONNECTOR_NOT_OWNED, no provider code.
    not_owned = BankFeedRefusedError("Consent not found for this company", code="CONNECTOR_NOT_OWNED", status=404)
    world.use(start_consent_signing=[not_owned, STARTED_2], revoke_consent=not_owned, create_consent=CREATED_2)
    assert (await restart(world)).data["attempt"]["authorisation_id"] == "auth-2"
    assert (await world.row())["session_id"] == "consent-2"

  async def test_a_new_consent_the_bank_refuses_too_is_the_answer_never_a_loop(self, world: World) -> None:
    connect = world.use(start_consent_signing=refusal("FORMAT_ERROR"), create_consent=CREATED_2)
    await world.add(**failed())
    outcome = await restart(world)
    assert (outcome.code, outcome.details["provider_code"]) == ("BANK_PROVIDER_REFUSED", "FORMAT_ERROR")
    assert len(connect.of("create_consent")) == 1
    assert len(connect.of("start_consent_signing")) == 2


def ask(**over: Any) -> dict[str, Any]:
  return {"bic": "SWEDSESS", "method": "qr", "signer": SIGNER, "now": NOW, **over}


@pytest.mark.asyncio
class TestThePsuIdAConsentWasCreatedWith:
  async def source(self, world: World, connection: str) -> str | None:
    found = await world.session.execute(text("SELECT source FROM bank_connection_psus WHERE connection_id = :id"), {"id": connection})
    return found.scalar_one_or_none()

  async def test_a_session_start_keeps_the_number_the_bank_accepted_the_consent_with_typed_or_on_file(self, world: World) -> None:
    world.use()
    on_file = (await service.start_bank_feed_consent(world.ctx, ask())).data["connection_id"]
    assert (await world.kept_number(on_file), await self.source(world, on_file)) == (OWNER, "on_file")

    # The e-mail-login person who typed their number: nothing on file, the typed one is kept.
    await world.signer_on_file(None)
    typed = (await service.start_bank_feed_consent(world.ctx, ask(signer=CO_SIGNER))).data["connection_id"]
    assert (await world.kept_number(typed), await self.source(world, typed)) == (TYPED, "typed")

  async def test_the_signatory_link_start_keeps_the_firmatecknares_typed_number_never_the_senders(self, world: World) -> None:
    connect = world.use()
    signer = {**CO_SIGNER, "lookupOnFile": False}
    outcome = await service.start_bank_feed_consent(world.ctx, ask(signer=signer, returnTo="koppla", returnOrigin=ORIGIN, returnToken="tok"))
    connection = outcome.data["connection_id"]
    assert (await world.kept_number(connection), await self.source(world, connection)) == (TYPED, "signatory_link")
    assert connect.of("create_consent")[0]["party"]["personalNumber"] == TYPED

  async def test_keeps_nothing_when_the_bank_refused_the_consent(self, world: World) -> None:
    world.use(create_consent=BankFeedRefusedError("no", code="CONNECTOR_AIS_REFUSED", status=400))
    assert not (await service.start_bank_feed_consent(world.ctx, ask())).ok
    kept = await world.session.execute(text("SELECT count(*) FROM bank_connection_psus WHERE company_id = :c"), {"c": world.company})
    assert kept.scalar_one() == 0

  async def test_a_restart_of_the_same_consent_sends_the_stored_number_and_keeps_it(self, world: World) -> None:
    connect = world.use(start_consent_signing=STARTED_2)
    connection = await world.add(**failed("SIGNING_SESSION_EXPIRED"))
    await world.created_with(connection, OTHER)
    assert (await restart(world, signer=SIGNER)).ok
    assert subset(connect.of("start_consent_signing")[0]["party"], {"personalNumber": OTHER, "psuIpAddress": "203.0.113.1", "psuUserAgent": "UA"})
    assert connect.of("create_consent") == []
    assert await world.kept_number(connection) == OTHER

  async def test_a_restart_that_creates_a_new_consent_overwrites_the_kept_number(self, world: World) -> None:
    connect = world.use(start_consent_signing=[ConsentOverError("over"), STARTED_2])
    # No number is kept: the typed one creates the new consent and is kept for it.
    connection = await world.add(consent_attempt={"method": "qr", "state": "failed", "co_signing": True})
    assert (await restart(world, signer=CO_SIGNER)).ok
    assert connect.of("create_consent")[0]["party"]["personalNumber"] == TYPED
    assert (await world.kept_number(connection), await self.source(world, connection)) == (TYPED, "typed")
    # A new consent has no co-signer yet.
    row = await world.row()
    assert (row["session_id"], row["consent_attempt"]["co_signing"]) == ("consent-1", False)

  async def test_a_second_signatory_signs_with_their_own_number_and_the_consents_reads_keep_the_kept_one(self, world: World) -> None:
    connect = world.use(start_consent_signing={**STARTED, "providerAuthorisationId": "auth-2"})
    connection = await world.add(**partly_signed())
    await world.created_with(connection, OTHER)
    second = {**CO_SIGNER, "lookupOnFile": False}
    assert (await restart(world, method="qr", signer=second)).ok
    signing = connect.of("start_consent_signing")[0]
    assert (signing["consentId"], signing["party"]["personalNumber"]) == ("consent-1", TYPED)
    assert await world.kept_number(connection) == OTHER
    assert subset((await world.row())["consent_attempt"], {"state": "pending", "co_signing": True})

    # The co-signer's poll: their number on the signing poll; the accounts read under the consent sends the kept one.
    polling = world.use(poll_consent_signing=valid("2027-04-10"))
    outcome = await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection, "signer": second})
    assert outcome.data["state"] == "valid"
    assert polling.of("poll_consent_signing")[0]["party"]["personalNumber"] == TYPED
    assert polling.of("accounts")[0]["party"]["personalNumber"] == OTHER
    assert await world.kept_number(connection) == OTHER

  async def test_an_ordinary_poll_sveas_second_consent_and_the_disconnect_send_the_kept_number(self, world: World) -> None:
    polling = world.use(poll_consent_signing=progress(challenge=CHALLENGE))
    connection = await world.add()
    await world.created_with(connection, OTHER)
    await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection, "signer": SIGNER})
    assert subset(polling.of("poll_consent_signing")[0]["party"], {"personalNumber": OTHER, "psuIpAddress": "203.0.113.1"})

    svea = world.use(get_bank_details={**BANK, "bic": "SVEASESS", "name": "Svea Bank", "affiliates": []}, create_consent=CREATED_2)
    await world.add(
      bic="SVEASESS",
      status="pending_selection",
      bank_name="Svea Bank",
      accounts_data=[stored()],
      consent_attempt={"method": "qr", "state": "pending", "selection": {"listing_only": True}},
    )
    await world.created_with(connection, OTHER)
    outcome = await service.select_bank_feed_accounts(
      world.ctx, {"connectionId": connection, "accounts": [{"uid": "ACC003", "enabled": True}], "signer": SIGNER, "now": NOW}
    )
    assert outcome.ok
    assert svea.of("create_consent")[0]["party"]["personalNumber"] == OTHER
    assert await world.kept_number(connection) == OTHER

    revoking = world.use()
    await world.add(status="active")
    await world.created_with(connection, OTHER)
    assert (await service.disconnect_bank_feed_connection(world.ctx, connection)).ok
    ended = revoking.of("revoke_consent")[0]
    assert ended["consentId"] == "consent-1"
    assert subset(ended["party"], {"personalNumber": OTHER, "psuIpAddress": None, "psuUserAgent": None})


LISTED = [stored(name="Företagskonto"), stored("ACC001", PRIVATE_IBAN, enabled=False, name="Privatkonto")]
CHOICE = [{"uid": "ACC003", "enabled": True, "ledgerAccount": "1930"}, {"uid": "ACC001", "enabled": False, "ledgerAccount": None}]
IMPORTED = {
  "ok": True,
  "bank": "Swedbank",
  "imported": 120,
  "duplicates": 3,
  "from_date": "2024-09-12",
  "to_date": "2026-10-12",
  "last_synced_at": "x",
}


def awaiting(*, replaced: str | None = None, **selection: Any) -> dict[str, Any]:
  """A connection awaiting account selection, as finalize leaves it."""
  kept = {"extended_history_days": 760, "listing_only": False, **({"replace_connection_id": replaced} if replaced else {}), **selection}
  return {"status": "pending_selection", "authorization_id": None, "accounts_data": LISTED, "consent_attempt": {"selection": kept}}


async def select(world: World, **over: Any) -> Any:
  return await service.select_bank_feed_accounts(world.ctx, {"connectionId": world.connection_id, "accounts": CHOICE, "signer": SIGNER, "now": NOW, **over})


@pytest.mark.asyncio
class TestSelect:
  async def test_saves_the_selection_reusing_the_ibans_cash_row_hands_over_the_replaced_row_and_runs_the_first_import(self, world: World) -> None:
    world.use()
    world.sync.answer = IMPORTED
    old = await world.enable_banking([])
    moved = await insert_transaction(world.session, world.company, world.user, bank_connection_id=UUID(old))
    cash = await insert_cash_account(world.session, world.company, ledger_account="1930", iban=IBAN)
    connection = await world.add(**awaiting(replaced=old))
    outcome = await select(world)
    assert outcome.ok
    assert outcome.data["sync"] == {"imported": 120, "duplicates": 3, "from": "2024-09-12", "to": "2026-10-12"}
    assert outcome.data["sync_pending"] is False
    assert subset(outcome.data["connection"], {"connection_id": connection, "status": "active"})
    assert world.saves == [
      [
        {"uid": "ACC003", "enabled": True, "currency": "SEK", "ledger_account": "1930", "reuse_cash_account_id": str(cash)},
        {"uid": "ACC001", "enabled": False, "currency": "SEK", "reuse_cash_account_id": None},
      ]
    ]
    assert subset(
      world.bus.of("bank_connection.account_selection_changed")[0],
      {"previousStatus": "pending_selection", "newStatus": "active", "enabledCount": 1, "totalCount": 2},
    )
    replaced = await world.row(old)
    assert (replaced["status"], replaced["session_id"], str(replaced["superseded_by"])) == ("revoked", None, connection)
    owner = await world.session.execute(text("SELECT bank_connection_id FROM transactions WHERE id = :id"), {"id": moved})
    assert str(owner.scalar_one()) == connection
    assert [e["connectionId"] for e in world.bus.of("bank_connection.superseded")] == [old]
    own_session, asked = world.sync.last
    assert subset(asked, {"connectionId": connection, "trigger": "initial", "signer": SIGNER})
    # Its own session, as the same caller: the import can outlive the request's.
    assert own_session is not world.session
    assert current_db_context(own_session) == current_db_context(world.session)

  async def test_takes_over_the_enable_banking_row_reading_the_same_account_and_keeps_one_still_reading_another(self, world: World) -> None:
    world.use()
    # The same account at Enable Banking, its IBAN written with spaces.
    same = await world.enable_banking([stored("eb-1", ACCOUNTS[0]["iban"])])
    # An account the new connection does not read: its feed stays.
    other = await world.enable_banking([stored("eb-2", "SE4550000000058398257466")], session_id="eb-other")
    # Koppla bank (or a flow started over): no replace_connection_id anywhere on the attempt.
    connection = await world.add(**awaiting())
    assert (await select(world)).data["connection"]["status"] == "active"
    assert ((await world.row(same))["status"], (await world.row(other))["status"]) == ("revoked", "active")
    assert [(e["connectionId"], e["supersededById"]) for e in world.bus.of("bank_connection.superseded")] == [(same, connection)]

  async def test_an_active_connection_saved_again_takes_over_a_live_row_it_now_reads_without_a_first_import(self, world: World) -> None:
    world.use()
    old = await world.enable_banking([stored("eb-1")])
    await world.add(**{**awaiting(), "status": "active"})
    outcome = await select(world, accounts=CHOICE[:1])
    assert (outcome.data["sync"], outcome.data["sync_pending"]) == (None, False)
    assert (await world.row(old))["status"] == "revoked"
    assert world.sync.calls == []

  async def test_keeps_the_selection_when_the_live_rows_cannot_be_read_and_hands_over_the_row_a_switch_named(
    self, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    world.use()
    named = await world.enable_banking([])
    reading_the_same = await world.enable_banking([stored("eb-1")], session_id="eb-other")
    await world.add(**awaiting(replaced=named))
    real = service._rows

    async def rows(ctx: Any, sql: str, **params: Any) -> Any:
      if "superseded_by IS NULL" in sql:
        raise DBAPIError(sql, params, Exception("read failed"))
      return await real(ctx, sql, **params)

    monkeypatch.setattr(service, "_rows", rows)
    assert (await select(world, accounts=CHOICE[:1])).ok
    assert ((await world.row(named))["status"], (await world.row(reading_the_same))["status"]) == ("revoked", "active")

  async def test_refuses_a_consent_still_signing_an_unknown_account_a_non_bank_ledger_and_nothing_selected(self, world: World) -> None:
    world.use()
    await world.add()
    assert (await select(world)).code == "BANK_CONSENT_NOT_READY"
    await world.add(**awaiting())
    for accounts, reason in (
      ([{"uid": "nope", "enabled": True}], "unknown_account"),
      ([{"uid": "ACC003", "enabled": True, "ledgerAccount": "3001"}], "not_a_bank_account"),
      ([{"uid": "ACC003", "enabled": False}], "none_selected"),
    ):
      outcome = await select(world, accounts=accounts)
      assert (outcome.code, outcome.details["reason"]) == ("VALIDATION_ERROR", reason)
    assert world.saves == []


@pytest.mark.asyncio
class TestTheFirstImportThatOutlastsTheWait:
  """2026-10-27: a two-year first import (3 447 rows, matching passes, the SIE-overlap sweep) held the account picker's spinner
  for 243 s and the platform cut the function at 300 s. The TS's fake timers are short waits here."""

  @pytest_asyncio.fixture
  async def importing(self, world: World, monkeypatch: pytest.MonkeyPatch) -> tuple[World, asyncio.Event, list[str]]:
    assert service.INITIAL_SYNC_ANSWER_MS <= 30_000 < service.INITIAL_SYNC_WAIT_MS
    monkeypatch.setattr(service, "INITIAL_SYNC_ANSWER_MS", 60)
    monkeypatch.setattr(service, "INITIAL_SYNC_WAIT_MS", 300)
    finish, done = asyncio.Event(), []

    async def run(_session: Any, input_: Any) -> dict[str, Any]:
      world.sync.calls.append(((_session, input_), {}))
      await finish.wait()
      done.append(input_["connectionId"])
      return {**IMPORTED, "imported": 42}

    monkeypatch.setattr(service.bank_feed_feed, "run_open_payments_sync", run)
    world.use()
    await world.add(**awaiting())
    return world, finish, done

  async def test_a_door_that_keeps_the_work_alive_answers_after_the_short_wait_and_hands_it_the_running_import(
    self, importing: tuple[World, asyncio.Event, list[str]]
  ) -> None:
    world, finish, done = importing
    kept: list[Callable[[], Any]] = []
    started = asyncio.get_running_loop().time()
    outcome = await select(world, keepAlive=kept.append)
    assert asyncio.get_running_loop().time() - started >= 0.06
    assert (outcome.data["sync"], outcome.data["sync_pending"]) == (None, True)
    assert outcome.data["connection"]["status"] == "active"
    assert len(kept) == 1
    # The import still runs as the person: the extended window needs them present.
    assert subset(world.sync.last[1], {"trigger": "initial", "signer": SIGNER})
    assert done == []
    finish.set()
    await kept[0]()
    assert done == [world.connection_id]
    assert service._running_imports == set()

  async def test_an_import_inside_the_short_wait_still_answers_with_its_count(self, importing: tuple[World, asyncio.Event, list[str]]) -> None:
    world, finish, _ = importing
    kept: list[Callable[[], Any]] = []
    finish.set()
    outcome = await select(world, keepAlive=kept.append)
    assert (outcome.data["sync"]["imported"], outcome.data["sync_pending"]) == (42, False)
    assert kept == []

  async def test_a_door_without_keep_alive_is_the_only_thing_running_the_import_so_it_waits_the_long_way(
    self, importing: tuple[World, asyncio.Event, list[str]]
  ) -> None:
    world, finish, _ = importing
    started = asyncio.get_running_loop().time()
    outcome = await select(world)
    assert asyncio.get_running_loop().time() - started >= 0.3
    assert (outcome.data["sync"], outcome.data["sync_pending"]) == (None, True)
    finish.set()
    await asyncio.gather(*service._running_imports)

  async def test_an_import_that_fails_leaves_the_selection_and_answers_pending(self, world: World) -> None:
    """Not in the TS suite: a rejected import was its Promise.race's null."""
    world.use()
    world.sync.answer = RuntimeError("bank down")
    await world.add(**awaiting())
    outcome = await select(world)
    assert (outcome.data["sync"], outcome.data["sync_pending"]) == (None, True)
    assert (await world.row())["status"] == "active"


@pytest.mark.asyncio
class TestSelectAtSvea:
  def listing(self, replaced: str | None = None) -> dict[str, Any]:
    return {**awaiting(listing_only=True, extended_history_days=365, replace_connection_id=replaced), "bic": "SVEASESS"}

  async def test_creates_the_second_consent_as_the_listing_consents_replacement_and_keeps_the_selection_on_the_row(self, world: World) -> None:
    connect = world.use(create_consent=CREATED_2)
    await world.add(**self.listing())
    outcome = await select(world, method="qr")
    assert (outcome.data["sync"], outcome.data["sync_pending"], outcome.data["connection"]["status"]) == (None, False, "pending")
    assert subset(outcome.data["attempt"], {"authorisation_id": "auth-1", "method": "qr", "state": "pending"})
    assert subset(connect.of("create_consent")[0], {"accounts": [{"iban": IBAN}], "replacesConsentId": "consent-1"})
    assert connect.revoked == []
    row = await world.row()
    assert (row["session_id"], row["status"]) == ("consent-2", "pending")
    attempt = row["consent_attempt"]
    assert subset(attempt, {"listing_only": False, "listing_consent_id": "consent-1"})
    assert subset(attempt["selection"], {"listing_only": False})
    assert attempt["selection"]["accounts"] == [
      {"uid": "ACC003", "enabled": True, "ledger_account": "1930"},
      {"uid": "ACC001", "enabled": False, "ledger_account": None},
    ]
    assert world.saves == []

  async def test_against_a_connect_without_replacements_ends_the_listing_consent_and_asks_once_more_without_naming_it(self, world: World) -> None:
    # A bank that keeps refusing the end: Connect releases its row anyway, so the second ask goes ahead.
    connect = world.use(create_consent=[quota(), CREATED_2], revoke_consent=ProviderUnavailableError("down", code="CONNECTOR_AIS_PROVIDER_FAILED"))
    await world.add(**self.listing())
    assert (await select(world, accounts=CHOICE[:1], method="qr")).data["connection"]["status"] == "pending"
    first, second = connect.of("create_consent")
    assert subset(first, {"replacesConsentId": "consent-1", "accounts": [{"iban": IBAN}]})
    assert second["accounts"] == [{"iban": IBAN}]
    assert "replacesConsentId" not in second
    assert connect.revoked == ["consent-1"]
    assert connect.order()[1:4] == ["create_consent", "revoke_consent", "create_consent"]
    row = await world.row()
    assert (row["session_id"], row["consent_attempt"]["listing_consent_id"]) == ("consent-2", "consent-1")

  async def test_answers_any_other_refusal_of_the_second_consent_without_ending_the_listing_consent(self, world: World) -> None:
    connect = world.use(create_consent=BankFeedRefusedError("refused", code="CONNECTOR_AIS_REFUSED", status=422))
    await world.add(**self.listing())
    assert (await select(world, accounts=CHOICE[:1], method="qr")).code == "BANK_PROVIDER_REFUSED"
    assert len(connect.of("create_consent")) == 1
    assert connect.revoked == []

  async def test_keeps_the_switchs_row_and_the_history_window_where_finalize_reads_them_at_the_top_of_the_attempt(self, world: World) -> None:
    world.use(create_consent=CREATED_2)
    old = await world.enable_banking()
    # The listing consent's row after finalize: the facts live under selection only.
    await world.add(**self.listing(old))
    assert (await select(world, accounts=CHOICE[:1], method="qr")).ok
    attempt = (await world.row())["consent_attempt"]
    assert subset(attempt, {"replace_connection_id": old, "extended_history_days": 365, "listing_only": False})
    assert attempt["selection"]["replace_connection_id"] == old

  async def test_starts_the_second_consent_on_the_banks_page_when_the_bank_signs_only_there_and_refuses_without_a_return(self, world: World) -> None:
    bank = {**BANK, "bic": "SVEASESS", "name": "Svea Bank", "decoupled": False, "redirect": True, "affiliates": []}
    connect = world.use(get_bank_details=bank, create_consent=CREATED_2, start_consent_signing=redirect_started("https://svea.example/sign", "auth-s2"))
    connection = await world.add(**self.listing())
    outcome = await select(world, accounts=CHOICE[:1], method="qr", returnTo="connections", returnOrigin=ORIGIN)
    assert subset(outcome.data["attempt"], {"authorisation_id": "auth-s2", "method": "redirect", "state": "pending"})
    assert outcome.data["attempt"]["challenge"]["redirectUrl"] == "https://svea.example/sign"
    assert subset(
      connect.of("start_consent_signing")[0],
      {
        "consentId": "consent-2",
        "method": "redirect",
        "returnUrl": f"{ORIGIN}/settings/connections?bank_connect={connection}",
        "returnState": connection,
      },
    )
    # The second consent is created for the page it is signed on, as the first is.
    assert subset(connect.of("create_consent")[0]["party"], {"bic": "SVEASESS", "redirectPreferred": True})
    assert subset((await world.row())["consent_attempt"], {"method": "redirect", "return_to": "connections", "listing_consent_id": "consent-1"})

    await world.add(**self.listing())
    bare = await select(world, accounts=CHOICE[:1], method="qr")
    assert (bare.code, bare.details["field"]) == ("VALIDATION_ERROR", "return_to")
    assert len(connect.of("create_consent")) == 1


@pytest.mark.asyncio
class TestSync:
  """Not in the TS suite, which left "Synka nu" to the route's mocks."""

  async def test_reads_the_connection_with_the_person_present_and_names_a_refusal(self, world: World) -> None:
    ask_ = {"connectionId": world.connection_id, "signer": SIGNER}
    assert (await service.sync_bank_feed_connection(world.ctx, ask_)).details == {"reason": "no_connector"}
    world.use()
    world.sync.answer = IMPORTED
    assert (await service.sync_bank_feed_connection(world.ctx, ask_)).data == IMPORTED
    assert subset(world.sync.last[1], {"trigger": "manual", "signer": SIGNER, "connectionId": world.connection_id})
    world.sync.answer = {"ok": False, "code": "BANK_CONSENT_OVER", "connection_id": world.connection_id}
    outcome = await service.sync_bank_feed_connection(world.ctx, ask_)
    assert (outcome.code, outcome.details) == ("BANK_CONSENT_OVER", {"connection_id": world.connection_id})
    assert (await service.sync_bank_feed_connection(world.ctx, {**ask_, "connectionId": "nope"})).code == "NOT_FOUND"


@pytest.mark.asyncio
class TestDisconnect:
  async def test_releases_the_connection_locally_then_ends_the_consent_under_the_openpayments_claim(self, world: World) -> None:
    connect = world.use()
    connection = await world.add(status="active")
    assert (await service.disconnect_bank_feed_connection(world.ctx, connection)).data == {"connection_id": connection}
    assert connect.revoked == ["consent-1"]
    assert world.revocations == [("openpayments", "consent-1", None), ("openpayments", "consent-1", True)]
    row = await world.row()
    assert row["status"] == "revoked"
    assert "unended_consent_id" not in row["consent_attempt"]
    assert [e["connectionId"] for e in world.bus.of("bank_connection.revoked")] == [connection]

  async def test_keeps_the_local_disconnect_when_the_bank_cannot_be_reached_and_answers_not_found_for_a_strangers_row(self, world: World) -> None:
    world.use(revoke_consent=ProviderUnavailableError("down", code="CONNECTOR_UNREACHABLE"))
    connection = await world.add(status="active")
    assert (await service.disconnect_bank_feed_connection(world.ctx, connection)).ok
    assert world.revocations[-1] == ("openpayments", "consent-1", False)
    # Connect keeps counting a consent the bank did not end as the company's bank connection (crm#1363): the removed row names
    # it for the next attempt.
    row = await world.row()
    assert row["status"] == "revoked"
    assert subset(row["consent_attempt"], {"method": "qr", "unended_consent_id": "consent-1"})
    assert (await service.disconnect_bank_feed_connection(world.ctx, str(uuid4()))).code == "NOT_FOUND"

  async def test_names_nothing_on_the_removed_row_when_recording_the_end_of_the_consent_fails(self, world: World) -> None:
    connect = world.use()
    connection = await world.add(status="active")
    async with refuse(world.session, "bank_session_revocations"):
      assert (await service.disconnect_bank_feed_connection(world.ctx, connection)).ok
    assert connect.revoked == ["consent-1"]
    assert world.revocations[-1] == ("openpayments", "consent-1", True)
    assert "unended_consent_id" not in (await world.row())["consent_attempt"]

  @pytest.mark.parametrize(
    "answer",
    [
      pytest.param(ConsentOverError("expired", status=410), id="over at the bank"),
      pytest.param(BankFeedRefusedError("not found", code="BANK_FEED_NOT_FOUND", status=404), id="unknown to the bank"),
    ],
  )
  async def test_names_nothing_on_the_removed_row_when_the_provider_says_the_consent_is_already_gone(self, world: World, answer: Exception) -> None:
    world.use(revoke_consent=answer)
    connection = await world.add(status="active")
    assert (await service.disconnect_bank_feed_connection(world.ctx, connection)).ok
    # Nothing is live to end or to bill: the claim records it as ended, and no retry is left behind.
    assert world.revocations[-1] == ("openpayments", "consent-1", True)
    assert "unended_consent_id" not in (await world.row())["consent_attempt"]

  async def test_the_company_deleted_consumers_wrapper_answers_a_dict_and_never_commits_the_callers_savepoint(self, world: World) -> None:
    """Not in the TS suite: api.transactions.service's form of the call, for a consumer that has no operation context."""
    connect = world.use()
    connection = await world.add(status="active")
    async with world.session.begin_nested() as savepoint:
      result = await transactions_service.disconnect_bank_feed_connection(world.session, str(world.company), str(world.user), connection)
      assert savepoint.is_active
      missing = await transactions_service.disconnect_bank_feed_connection(world.session, str(world.company), str(world.user), str(uuid4()))
    assert result == {"ok": True, "data": {"connection_id": connection}}
    assert missing == {"ok": False, "code": "NOT_FOUND"}
    assert connect.revoked == ["consent-1"]


@pytest.mark.asyncio
class TestStartAtNordeaCorporateNetbank:
  NORDEA = {**BANK, "bic": "NDEASESS", "name": "Nordea", "decoupled": True, "redirect": True, "affiliates": []}

  async def test_sends_the_typed_logon_id_in_the_party_of_the_consent_and_its_bankid_start(self, world: World) -> None:
    connect = world.use(get_bank_details=self.NORDEA)
    outcome = await service.start_bank_feed_consent(world.ctx, ask(bic="NDEASESS", signer={**SIGNER, "psuAuthoriserId": " corp-user-1 "}))
    assert outcome.ok
    assert subset(connect.of("start_consent_signing")[0]["party"], {"bic": "NDEASESS", "psuAuthoriserId": "corp-user-1"})

  async def test_names_the_missing_logon_id_in_the_banks_words_when_the_bank_refuses_the_start_for_it(self, world: World) -> None:
    world.use(get_bank_details=self.NORDEA, start_consent_signing=refusal("PSU_AUTHORISER_ID_MISSING"))
    outcome = await service.start_bank_feed_consent(world.ctx, ask(bic="NDEASESS"))
    sentence = "Nordea Corporate Netbank behöver ert inloggnings-ID. Fyll i det och försök igen."
    assert (outcome.ok, outcome.code, outcome.message_sv) == (False, "BANK_PROVIDER_REFUSED", sentence)
    assert outcome.details == {"provider_code": "PSU_AUTHORISER_ID_MISSING", "provider_text": sentence}

  async def test_says_any_known_refusal_in_its_words_logs_the_banks_code_and_keeps_the_generic_refusal_for_an_unknown_code(self, world: World) -> None:
    world.use(get_bank_details=self.NORDEA, start_consent_signing=refusal("PSU_OPEN_BANKING_RIGHTS_MISSING"))
    with structlog.testing.capture_logs() as logs:
      known = await service.start_bank_feed_consent(world.ctx, ask(bic="NDEASESS"))
    assert known.code == "BANK_PROVIDER_REFUSED"
    assert known.message_sv == (
      "Behörighet saknas för att utföra förfrågningar i Open Banking. Lägg till tredjepartstjänster (API/Open Banking) i internetbanken."
    )
    logged = next(entry for entry in logs if entry["event"] == "bank provider refused")
    assert subset(logged, {"code": "CONNECTOR_AIS_REFUSED", "provider_code": "PSU_OPEN_BANKING_RIGHTS_MISSING", "status": 422})

    world.use(get_bank_details=self.NORDEA, start_consent_signing=refusal("SOMETHING_NEW"))
    unknown = await service.start_bank_feed_consent(world.ctx, ask(bic="NDEASESS"))
    assert (unknown.code, unknown.details["provider_code"], unknown.message_sv) == ("BANK_PROVIDER_REFUSED", "SOMETHING_NEW", None)
