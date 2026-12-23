"""Port of src/lib/bank-feed/__tests__/service.test.ts (78 cases), first half: the helpers, the bank list, starting and
polling a consent (api.transactions.bank_feed_service). The second half is test_bank_feed_service_selection.py; the world
both run in is bank_feed_service_world."""

from typing import Any
from urllib.parse import parse_qs, urlparse
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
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
  World,
  bank_account,
  progress,
  quota,
  redirect_started,
  stored,
  valid,
)
from api.tests.banking.conftest import insert_cash_account, refuse
from api.tests.banking.pg_world import subset
from api.transactions import bank_feed_service as service
from api.transactions.bank_feed_errors import BankFeedRefusedError, ConsentOverError, ProviderUnavailableError
from api.transactions.bank_feed_views import consent_step, to_stored_accounts
from sqlalchemy.ext.asyncio import AsyncSession


@pytest_asyncio.fixture
async def world(session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> World:
  return await World.create(session, user, company, monkeypatch)


def ask(**over: Any) -> dict[str, Any]:
  return {"bic": "SWEDSESS", "method": "qr", "signer": SIGNER, "replaceConnectionId": None, "now": NOW, **over}


class TestHelpers:
  def test_reads_the_bankid_step_from_the_sca_status(self) -> None:
    assert consent_step("authenticationStarted") == "identify"
    assert consent_step("psuIdentified") == "identify"
    assert consent_step("started") == "consent"
    assert consent_step("authorisationStarted") == "consent"
    assert consent_step("finalised") is None
    assert consent_step(None) is None

  def test_stores_the_company_accounts_selected_with_their_balance_and_the_signers_own_unselected_and_bare(self) -> None:
    accounts = to_stored_accounts(ACCOUNTS, "2026-10-12T10:00:00Z")
    assert accounts[0] == {
      "uid": "ACC003",
      "currency": "SEK",
      "enabled": True,
      "iban": IBAN,
      "bban": "80000052131234567",
      "name": "Företagskonto",
      "usage": "ORGA",
      "balance": 1200.5,
      "available_balance": 1100,
      "balance_updated_at": "2026-10-12T10:00:00Z",
    }
    assert accounts[1] == {"uid": "ACC001", "currency": "SEK", "enabled": False, "iban": PRIVATE_IBAN, "name": "Privatkonto", "usage": "PRIV"}
    assert to_stored_accounts([{**ACCOUNTS[1], "usage": None}], "x")[0]["enabled"] is True


@pytest.mark.asyncio
class TestListBankFeedBanks:
  async def test_runs_the_door_first_and_answers_its_reason(self, world: World) -> None:
    world.door = {"ok": False, "reason": "not_in_pilot"}
    outcome = await service.list_bank_feed_banks(world.ctx)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "OPEN_BANKING_NOT_AVAILABLE", {"reason": "not_in_pilot"})

  async def test_forwards_the_providers_bank_names_unchanged(self, world: World) -> None:
    world.use()
    outcome = await service.list_bank_feed_banks(world.ctx)
    assert outcome.ok
    assert outcome.data == {"banks": [{"bic": "SWEDSESS", "name": "Swedbank", "logo_url": None, "decoupled": True, "redirect": None, "reached": True}]}

  async def test_says_a_bank_on_the_coverage_list_is_not_reached_unless_the_company_is_in_the_pilot_for_those(self, world: World) -> None:
    banks = [
      {"bic": bic, "name": name, "logoUrl": None, "decoupled": decoupled, "redirect": redirect}
      for bic, name, decoupled, redirect in (("SWEDSESS", "Swedbank", True, None), ("SVEASESS", "Svea Bank", False, True), ("TRWIBEB1", "Wise", False, True))
    ]
    world.use(banks={"value": banks})

    async def reached() -> list[tuple[str, bool]]:
      return [(b["bic"], b["reached"]) for b in (await service.list_bank_feed_banks(world.ctx)).data["banks"]]

    assert await reached() == [("SWEDSESS", True), ("SVEASESS", True), ("TRWIBEB1", False)]
    world.reaches_uncovered = True
    assert await reached() == [("SWEDSESS", True), ("SVEASESS", True), ("TRWIBEB1", True)]
    assert str(world.company) in world.uncovered_pilot


@pytest.mark.asyncio
class TestStart:
  async def test_says_another_connection_holds_the_companys_place_when_connect_refuses_over_the_quota(self, world: World) -> None:
    connect = world.use(create_consent=quota())
    outcome = await service.start_bank_feed_consent(world.ctx, ask())
    assert (outcome.ok, outcome.code, outcome.details) == (False, "BANK_CONNECTION_IN_PROGRESS", None)
    # Nothing the company holds could be freed: no second ask, nothing ended.
    assert len(connect.of("create_consent")) == 1
    assert connect.revoked == []

  async def test_a_renewal_ends_the_consent_it_replaces_and_asks_once_more(self, world: World) -> None:
    connect = world.use(create_consent=[quota(), CREATED])
    old = await world.add(str(uuid4()), status="error", session_id="consent-0")
    outcome = await service.start_bank_feed_consent(world.ctx, ask(replaceConnectionId=old))
    assert outcome.ok
    assert outcome.data["attempt"]["state"] == "pending"
    assert connect.order() == ["get_bank_details", "create_consent", "revoke_consent", "create_consent", "start_consent_signing"]
    assert connect.revoked == ["consent-0"]
    # A Connect without replacements refused the named one; the second ask names nothing, since the consent it replaced has
    # just been ended.
    first, second = connect.of("create_consent")
    assert first["replacesConsentId"] == "consent-0"
    assert "replacesConsentId" not in second
    assert "replacedPersonalNumber" not in second

  async def test_ends_the_unended_consent_of_a_removed_connection_clears_it_from_the_row_and_asks_once_more(self, world: World) -> None:
    connect = world.use(create_consent=[quota(), CREATED])
    removed = await world.add(
      str(uuid4()),
      status="revoked",
      session_id=None,
      authorization_id=None,
      consent_attempt={"selection": {"listing_only": False}, "unended_consent_id": "consent-gone"},
    )
    assert (await service.start_bank_feed_consent(world.ctx, ask())).ok
    assert world.revocations == [("openpayments", "consent-gone", None), ("openpayments", "consent-gone", True)]
    assert connect.revoked == ["consent-gone"]
    assert (await world.row(removed))["consent_attempt"] == {"selection": {"listing_only": False}}
    assert connect.order()[1:4] == ["create_consent", "revoke_consent", "create_consent"]

  async def test_keeps_the_refusal_and_the_unended_consent_on_the_row_when_the_bank_still_does_not_end_it(self, world: World) -> None:
    connect = world.use(create_consent=quota(), revoke_consent=ProviderUnavailableError("down", code="CONNECTOR_AIS_PROVIDER_FAILED"))
    removed = await world.add(str(uuid4()), status="revoked", session_id=None, consent_attempt={"unended_consent_id": "consent-gone"})
    outcome = await service.start_bank_feed_consent(world.ctx, ask())
    assert (outcome.ok, outcome.code) == (False, "BANK_CONNECTION_IN_PROGRESS")
    assert world.revocations[-1] == ("openpayments", "consent-gone", False)
    assert (await world.row(removed))["consent_attempt"] == {"unended_consent_id": "consent-gone"}
    assert len(connect.of("create_consent")) == 1

  async def test_a_consent_the_bank_ended_counts_as_ended_when_its_outcome_cannot_be_recorded(self, world: World) -> None:
    connect = world.use(create_consent=[quota(), CREATED])
    removed = await world.add(str(uuid4()), status="revoked", session_id=None, consent_attempt={"unended_consent_id": "consent-gone"})
    async with refuse(world.session, "bank_session_revocations"):
      assert (await service.start_bank_feed_consent(world.ctx, ask())).ok
    assert world.revocations[-1] == ("openpayments", "consent-gone", True)
    assert connect.revoked == ["consent-gone"]
    assert (await world.row(removed))["consent_attempt"] == {}
    assert len(connect.of("create_consent")) == 2

  async def test_frees_nothing_for_any_other_refusal(self, world: World) -> None:
    connect = world.use(create_consent=BankFeedRefusedError("refused", code="CONNECTOR_AIS_REFUSED", status=422))
    await world.add(str(uuid4()), status="revoked", session_id=None, consent_attempt={"unended_consent_id": "consent-gone"})
    outcome = await service.start_bank_feed_consent(world.ctx, ask())
    assert (outcome.ok, outcome.code) == (False, "BANK_PROVIDER_REFUSED")
    assert world.revocations == []
    assert connect.revoked == []
    assert len(connect.of("create_consent")) == 1

  async def test_creates_the_consent_stores_the_pending_attempt_and_starts_bankid(self, world: World) -> None:
    connect = world.use()
    long_ago = "2026-10-01T00:00:00Z"
    stale = await world.add(
      str(uuid4()), bic="ESSESESS", created_at=long_ago, session_id="consent-old", consent_attempt={"state": "pending", "started_at": long_ago}
    )
    joint = await world.add(str(uuid4()), created_at=long_ago, session_id="consent-joint", consent_attempt={"state": "partially_authorised"})
    outcome = await service.start_bank_feed_consent(world.ctx, ask())
    assert outcome.ok
    connection = outcome.data["connection_id"]
    assert outcome.data["attempt"] == {
      "authorisation_id": "auth-1",
      "method": "qr",
      "state": "pending",
      "challenge": CHALLENGE,
      "sca_status": "authenticationStarted",
      "step": "identify",
      "failure_code": None,
      "failure_text": None,
    }
    assert [c for c in connect.calls if c[0] == "create_consent"] == [
      (
        "create_consent",
        str(world.company),
        {
          "party": {
            "orgNumber": "5595386219",
            "accountContext": "corporate",
            "bic": "SWEDSESS",
            "personalNumber": OWNER,
            "psuIpAddress": "203.0.113.1",
            "psuUserAgent": "UA",
            "affiliatedAspspId": None,
          },
          "validUntil": "2027-04-10",
        },
      )
    ]
    # The abandoned attempt's consent is ended before the new one is created, so it cannot hold the company's one bank
    # connection at Connect; the joint attempt waiting for its second signatory is left alone.
    assert {str(r["id"]) for r in await world.attempts()} == {joint, connection}
    assert stale not in {joint, connection}
    assert connect.revoked == ["consent-old"]
    assert connect.order().index("revoke_consent") < connect.order().index("create_consent")
    row = await world.row(connection)
    assert subset(
      row,
      {
        "aggregator": "open_payments",
        "provider": "open_payments",
        "bank_name": "Swedbank",
        "bic": "SWEDSESS",
        "session_id": "consent-1",
        "status": "pending",
        "psu_type": "business",
        "authorization_id": "auth-1",
      },
    )
    assert row["consent_expires"].isoformat() == "2027-04-10T21:59:59+00:00"
    assert subset(
      row["consent_attempt"],
      {
        "method": "qr",
        "state": "pending",
        "sca_status": "authenticationStarted",
        "listing_only": False,
        "replace_connection_id": None,
        "extended_history_days": 760,
      },
    )
    assert subset(connect.of("start_consent_signing")[0], {"consentId": "consent-1", "method": "qr"})
    assert await world.kept_number(connection) == OWNER

  async def test_defaults_an_enskild_firma_to_the_private_context_remembers_a_switch_and_marks_svea_as_listing_only(self, world: World) -> None:
    connect = world.use(get_bank_details={**BANK, "bic": "SVEASESS", "name": "Svea Bank", "affiliates": []})
    await world.entity_type("enskild_firma")
    old = await world.enable_banking()
    outcome = await service.start_bank_feed_consent(world.ctx, ask(bic="SVEASESS", method="same_device", replaceConnectionId=old))
    assert outcome.ok
    row = await world.row(outcome.data["connection_id"])
    assert row["psu_type"] == "personal"
    assert subset(row["consent_attempt"], {"listing_only": True, "replace_connection_id": old})
    assert connect.of("create_consent")[0]["party"]["accountContext"] == "private"

  async def test_renews_an_open_payments_row_which_fixes_the_bank_and_is_superseded_by_finalize(self, world: World) -> None:
    connect = world.use(poll_consent_signing=valid("2027-04-10"))
    old = await world.add(
      str(uuid4()),
      status="active",
      affiliated_aspsp_id="08999",
      bank_name="Sparbanken Nord",
      psu_type="personal",
      session_id="consent-0",
      accounts_data=[stored()],
    )
    # The old consent was created with another signatory's number than the one renewing now.
    await world.created_with(old, OTHER)
    # The browser resolved the sparbank to Swedbank's BIC and sends its default context; the row wins on both.
    outcome = await service.start_bank_feed_consent(world.ctx, ask(accountContext="corporate", replaceConnectionId=old))
    assert outcome.ok
    assert outcome.data["attempt"]["state"] == "pending"
    connection = outcome.data["connection_id"]
    row = await world.row(connection)
    assert subset(row, {"bank_name": "Sparbanken Nord", "bic": "SWEDSESS", "affiliated_aspsp_id": "08999", "psu_type": "personal"})
    assert subset(row["consent_attempt"], {"replace_connection_id": None, "renews_connection_id": old})
    created = connect.of("create_consent")[0]
    assert subset(created["party"], {"affiliatedAspspId": "08999", "accountContext": "private"})
    # The old consent stays live until the new one is valid: named, with the number it was created with, and never ended here.
    assert subset(created, {"replacesConsentId": "consent-0", "replacedPersonalNumber": OTHER})
    assert connect.revoked == []
    assert (await world.row(old))["status"] == "active"

    # Once the new consent is valid, finalize supersedes the old row of the same bank (by name), and the feed says so.
    polled = await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection})
    assert subset(polled.data, {"state": "valid", "status": "pending_selection"})
    assert [(e["connectionId"], e["supersededById"]) for e in world.bus.of("bank_connection.superseded")] == [(old, connection)]
    assert (await world.row(old))["status"] == "revoked"

    # A browser naming another bank for a renewal is refused before anything is created.
    other = await service.start_bank_feed_consent(world.ctx, ask(bic="ESSESESS", replaceConnectionId=connection))
    assert (other.code, other.details) == ("VALIDATION_ERROR", {"field": "bic", "reason": "renewal_other_bank"})
    assert len(connect.of("create_consent")) == 1

  async def test_refuses_a_closed_door_an_unknown_bank_a_missing_personnummer_and_an_unknown_replaced_row(self, world: World) -> None:
    async def code(**over: Any) -> str | None:
      return (await service.start_bank_feed_consent(world.ctx, ask(**over))).code

    assert await code() == "OPEN_BANKING_NOT_AVAILABLE"
    world.use(get_bank_details=BankFeedRefusedError("x", code="BANK_FEED_NOT_FOUND", status=404))
    assert await code(bic="XXXXSESS") == "BANK_CONSENT_UNKNOWN_BANK"
    world.use()
    await world.signer_on_file(None)
    assert await code() == "BANK_CONSENT_PERSONAL_NUMBER_REQUIRED"
    await world.signer_on_file(OWNER)
    revoked = await world.enable_banking(status="revoked")
    assert await code(replaceConnectionId=revoked) == "NOT_FOUND"
    gone = await service.start_bank_feed_consent(world.ctx, ask(replaceConnectionId=str(uuid4())))
    assert (gone.code, gone.details) == ("NOT_FOUND", {"field": "replace_connection_id"})

  async def test_ends_a_consent_nothing_points_at_when_the_row_cannot_be_stored_and_reports_a_redirect_only_bank(self, world: World) -> None:
    connect = world.use()
    async with refuse(world.session, "bank_connections", "INSERT"):
      assert (await service.start_bank_feed_consent(world.ctx, ask())).code == "INTERNAL_ERROR"
    assert connect.revoked == ["consent-1"]

    world.use(start_consent_signing=redirect_started("https://bank"))
    assert (await service.start_bank_feed_consent(world.ctx, ask())).code == "BANK_CONSENT_REDIRECT_UNSUPPORTED"
    assert subset((await world.attempts())[0]["consent_attempt"], {"state": "failed", "failure_code": "SCA_REDIRECT_UNSUPPORTED"})


@pytest.mark.asyncio
class TestStartOnTheBanksOwnPage:
  async def test_starts_a_redirect_only_bank_on_its_page_with_the_return_url_and_names_the_sparbank(self, world: World) -> None:
    connect = world.use(get_bank_details={**BANK, "decoupled": False, "redirect": True}, start_consent_signing=redirect_started("https://bank.example/sign"))
    # The browser asked for a QR: the bank cannot do that, so its page is used, since the caller said where to come back.
    outcome = await service.start_bank_feed_consent(world.ctx, ask(affiliatedAspspId="08999", returnTo="connections", returnOrigin=ORIGIN))
    assert outcome.ok
    connection = outcome.data["connection_id"]
    assert subset(outcome.data["attempt"], {"method": "redirect", "state": "pending"})
    assert subset(outcome.data["attempt"]["challenge"], {"approach": "redirect", "redirectUrl": "https://bank.example/sign"})
    party = {"bic": "SWEDSESS", "affiliatedAspspId": "08999"}
    assert subset(connect.of("create_consent")[0]["party"], party)
    signing = connect.of("start_consent_signing")[0]
    assert subset(signing.pop("party"), party)
    assert signing == {
      "consentId": "consent-1",
      "method": "redirect",
      "returnUrl": f"{ORIGIN}/settings/connections?bank_connect={connection}",
      "returnState": connection,
    }
    row = await world.row(connection)
    assert subset(row, {"bank_name": "Sparbanken Nord", "affiliated_aspsp_id": "08999", "authorization_id": "auth-r"})
    assert subset(row["consent_attempt"], {"method": "redirect", "state": "pending", "return_to": "connections"})

  async def test_a_white_label_host_returns_through_the_hop_on_the_canonical_origin_the_brand_page_named(self, world: World) -> None:
    connect = world.use(get_bank_details={**BANK, "decoupled": False, "redirect": True}, start_consent_signing=redirect_started("https://bank.example/sign"))
    brand = "https://app.brand.example"
    outcome = await service.start_bank_feed_consent(world.ctx, ask(returnTo="connections", returnOrigin=brand))
    assert outcome.ok
    hop = urlparse(connect.of("start_consent_signing")[0]["returnUrl"])
    assert f"{hop.scheme}://{hop.netloc}" == ORIGIN
    # Fortknox's hop page (Accounted: /api/bank/return).
    assert hop.path == "/bank/return"
    assert parse_qs(hop.query)["to"] == [f"{brand}/settings/connections?bank_connect={outcome.data['connection_id']}"]

  async def test_keeps_the_persons_method_at_a_bank_that_signs_both_ways_and_refuses_a_redirect_without_a_return(self, world: World) -> None:
    both = world.use(get_bank_details={**BANK, "redirect": True})
    outcome = await service.start_bank_feed_consent(world.ctx, ask(returnTo="banking", returnOrigin=ORIGIN))
    assert outcome.data["attempt"]["method"] == "qr"
    signing = both.of("start_consent_signing")[0]
    assert {k: v for k, v in signing.items() if k != "party"} == {"consentId": "consent-1", "method": "qr"}
    row = await world.row(outcome.data["connection_id"])
    assert row["bank_name"] == "Swedbank"
    assert subset(row["consent_attempt"], {"method": "qr", "return_to": "banking"})

    connect = world.use()
    refusal = await service.start_bank_feed_consent(world.ctx, ask(method="redirect"))
    assert (refusal.code, refusal.details["field"]) == ("VALIDATION_ERROR", "return_to")
    assert connect.of("create_consent") == []

  async def test_a_bank_that_signs_in_our_screen_anyway_answers_a_redirect_start_with_a_qr(self, world: World) -> None:
    connect = world.use(get_bank_details={**BANK, "redirect": True})
    outcome = await service.start_bank_feed_consent(world.ctx, ask(method="redirect", returnTo="connections", returnOrigin=ORIGIN))
    connection = outcome.data["connection_id"]
    assert subset(outcome.data["attempt"], {"method": "qr", "state": "pending", "challenge": CHALLENGE, "step": "identify"})
    assert subset(connect.of("start_consent_signing")[0], {"method": "redirect", "returnState": connection})
    assert subset((await world.row(connection))["consent_attempt"], {"method": "qr", "state": "pending"})

  async def test_creates_the_consent_for_the_way_it_will_be_signed(self, world: World) -> None:
    # SEB refused every "Signera hos banken" from a phone: the consent was created for BankID in our screen and the signing
    # asked for the bank's page ("request does not match the SCA flow the resource was created with").
    page = world.use(get_bank_details={**BANK, "redirect": True}, start_consent_signing=redirect_started("https://bank.example/sign"))
    outcome = await service.start_bank_feed_consent(world.ctx, ask(method="redirect", returnTo="connections", returnOrigin=ORIGIN))
    assert outcome.data["attempt"]["method"] == "redirect"
    assert subset(page.of("create_consent")[0]["party"], {"bic": "SWEDSESS", "redirectPreferred": True})

    screen = world.use(get_bank_details={**BANK, "redirect": True})
    outcome = await service.start_bank_feed_consent(world.ctx, ask(returnTo="connections", returnOrigin=ORIGIN))
    assert outcome.data["attempt"]["method"] == "qr"
    assert "redirectPreferred" not in screen.of("create_consent")[0]["party"]

  async def test_an_unknown_sparbank_is_refused_before_the_consent_exists(self, world: World) -> None:
    connect = world.use()
    outcome = await service.start_bank_feed_consent(world.ctx, ask(affiliatedAspspId="nope"))
    assert (outcome.code, outcome.details["field"]) == ("VALIDATION_ERROR", "affiliated_aspsp_id")
    assert connect.of("create_consent") == []


@pytest.mark.asyncio
class TestBankDetails:
  async def test_answers_the_banks_signing_ways_and_its_sparbanker_through_the_door_and_names_an_unknown_bank(self, world: World) -> None:
    world.use(get_bank_details={**BANK, "redirect": True})
    assert (await service.get_bank_feed_bank_details(world.ctx, "SWEDSESS")).data == {
      "bic": "SWEDSESS",
      "name": "Swedbank",
      "decoupled": True,
      "redirect": True,
      "affiliates": [{"id": "08999", "name": "Sparbanken Nord"}],
      "transaction_history_max_days": 88,
      "extended_transaction_history_max_days": 760,
    }
    world.use(get_bank_details=BankFeedRefusedError("x", code="BANK_FEED_NOT_FOUND", status=404))
    assert (await service.get_bank_feed_bank_details(world.ctx, "XXXXSESS")).code == "BANK_CONSENT_UNKNOWN_BANK"
    world.door = {"ok": False, "reason": "not_in_pilot"}
    closed = await service.get_bank_feed_bank_details(world.ctx, "SWEDSESS")
    assert (closed.code, closed.details) == ("OPEN_BANKING_NOT_AVAILABLE", {"reason": "not_in_pilot"})


@pytest.mark.asyncio
class TestOverview:
  """Not in the TS suite: the two reads, which it left to the routes' mocks."""

  async def test_lists_the_live_connections_newest_first_and_whether_the_person_has_a_number_on_file(self, world: World) -> None:
    older = await world.add(str(uuid4()), status="active", session_id="c-0", created_at="2026-10-01T00:00:00Z", accounts_data=[stored(ledger_account="1930")])
    newer = await world.add(status="expired", created_at="2026-10-02T00:00:00Z")
    await world.add(str(uuid4()), status="revoked", session_id=None)
    await world.enable_banking()
    outcome = await service.get_bank_feed_overview(world.ctx)
    assert (outcome.data["available"], outcome.data["reason"], outcome.data["signer_known"]) == (False, "no_connector", True)
    assert [c["connection_id"] for c in outcome.data["connections"]] == [newer, older]
    assert outcome.data["connections"][1]["accounts"] == [
      {"uid": "ACC003", "name": None, "iban": IBAN, "currency": "SEK", "enabled": True, "ledger_account": "1930", "usage": None}
    ]
    world.use()
    await world.signer_on_file(None)
    open_ = (await service.get_bank_feed_overview(world.ctx)).data
    assert (open_["available"], open_["reason"], open_["signer_known"]) == (True, None, False)

  async def test_reads_one_connection_and_finds_no_other_aggregators_row_nor_a_malformed_id(self, world: World) -> None:
    connection = await world.add()
    assert (await service.get_bank_feed_connection(world.ctx, connection)).data["connection_id"] == connection
    for unknown in (await world.enable_banking(), str(uuid4()), "not-a-uuid"):
      assert (await service.get_bank_feed_connection(world.ctx, unknown)).code == "NOT_FOUND"


SVEA_ATTEMPT = {"method": "qr", "state": "pending", "listing_only": False}


async def svea_second(
  world: World, chosen: list[dict[str, Any]], listed: list[dict[str, Any]] | None = None, replaced: str | None = None, **attempt: Any
) -> str:
  """Svea's second consent, signed for and awaiting its poll."""
  selection = {"listing_only": False, "accounts": chosen, "replace_connection_id": replaced, "extended_history_days": 365}
  return await world.add(
    bic="SVEASESS",
    bank_name="Svea Bank",
    session_id="consent-2",
    accounts_data=listed if listed is not None else [stored(c["uid"], IBAN if c["uid"] == "ACC003" else PRIVATE_IBAN) for c in chosen],
    consent_attempt={**SVEA_ATTEMPT, **attempt, "selection": selection},
  )


def choice(uid: str, ledger: str | None = None, *, enabled: bool = True) -> dict[str, Any]:
  return {"uid": uid, "enabled": enabled, "ledger_account": ledger}


def saved(uid: str, ledger: str | None = None, *, enabled: bool = True, currency: str = "SEK") -> dict[str, Any]:
  return {"uid": uid, "enabled": enabled, "currency": currency, **({"ledger_account": ledger} if ledger else {}), "reuse_cash_account_id": None}


@pytest.mark.asyncio
class TestPoll:
  async def test_answers_fresh_bankid_data_while_pending_with_the_step_and_records_the_state_change(self, world: World) -> None:
    fresh = {**CHALLENGE, "qrData": "bankid.qr.2"}
    connect = world.use(poll_consent_signing=progress(challenge=fresh))
    connection = await world.add()
    outcome = await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection, "signer": SIGNER})
    assert outcome.ok
    assert outcome.data == {
      "connection_id": connection,
      "state": "pending",
      "method": "qr",
      "challenge": fresh,
      "sca_status": "started",
      "step": "consent",
      "failure_code": None,
      "failure_text": None,
      "status": "pending",
    }
    asked = connect.of("poll_consent_signing")[0]
    assert subset(asked, {"consentId": "consent-1", "providerAuthorisationId": "auth-1", "method": "qr"})
    # PSU-ID on the poll too: the signed-in person's number on file when none was typed.
    assert asked["party"]["personalNumber"] == OWNER
    assert subset((await world.row())["consent_attempt"], {"state": "pending", "sca_status": "started"})

  async def test_a_typed_personnummer_wins_over_the_one_on_file_and_the_poll_goes_on_without_either(self, world: World) -> None:
    connect = world.use(poll_consent_signing=progress(challenge=CHALLENGE))
    connection = await world.add()
    await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection, "signer": {**SIGNER, "personalNumber": "900209-2386"}})
    assert connect.of("poll_consent_signing")[-1]["party"]["personalNumber"] == "199002092386"
    await world.signer_on_file(None)
    assert (await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection})).data["state"] == "pending"
    assert connect.of("poll_consent_signing")[-1]["party"]["personalNumber"] is None

  async def test_keeps_a_failed_attempt_with_the_swedish_meaning_of_the_banks_code_and_a_partially_authorised_one_alive(self, world: World) -> None:
    world.use(poll_consent_signing=progress("failed", failureCode="AUTHENTICATION_SESSION_PSU_CANCELLED", scaStatus="failed"))
    connection = await world.add()
    outcome = await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection})
    assert subset(
      outcome.data,
      {"state": "failed", "failure_code": "AUTHENTICATION_SESSION_PSU_CANCELLED", "failure_text": "Användaren avbröt autentiseringen."},
    )
    assert subset((await world.row())["consent_attempt"], {"state": "failed", "failure_code": "AUTHENTICATION_SESSION_PSU_CANCELLED"})

    world.use(poll_consent_signing=progress("partially_authorised", scaStatus="finalised", consentStatus="partiallyAuthorised"))
    await world.add()
    assert (await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection})).data["state"] == "partially_authorised"
    assert (await world.row())["consent_attempt"]["state"] == "partially_authorised"

  async def test_on_valid_reads_the_accounts_finalizes_and_answers_each_account_with_its_ledger_suggestion(self, world: World) -> None:
    world.use(poll_consent_signing=valid())
    connection = await world.add()
    older = await world.add(str(uuid4()), status="active", session_id="c-0", accounts_data=[stored()])
    await world.enable_banking([stored("eb-1", dedup_scope="eb-legacy")])
    await insert_cash_account(world.session, world.company, ledger_account="1930", iban=IBAN)
    outcome = await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection})
    assert subset(
      outcome.data,
      {"state": "valid", "status": "pending_selection", "consent_expires": "2027-03-29T21:59:59Z", "needs_second_consent": False},
    )
    company, own = outcome.data["accounts"]
    assert subset(
      company,
      {
        "uid": "ACC003",
        "preselected": True,
        "enabled": True,
        "suggested_ledger_account": "1930",
        "matches_existing": "1930",
        "ledger_kept": False,
        "iban": IBAN,
      },
    )
    assert subset(
      own, {"uid": "ACC001", "preselected": False, "enabled": False, "suggested_ledger_account": "1931", "matches_existing": None, "ledger_kept": False}
    )
    row = await world.row()
    assert (row["status"], row["authorization_id"], row["error_message"]) == ("pending_selection", None, None)
    assert row["consent_expires"].isoformat() == "2027-03-29T21:59:59+00:00"
    # The accounts as to_stored_accounts makes them, the Enable Banking feed's dedup scope adopted.
    observed = row["accounts_data"][0]["balance_updated_at"]
    expected = to_stored_accounts(ACCOUNTS, observed)
    assert row["accounts_data"] == [{**expected[0], "dedup_scope": "eb-legacy"}, expected[1]]
    assert row["consent_attempt"] == {"selection": {"listing_only": False, "extended_history_days": 760}}
    assert [e["accountCount"] for e in world.bus.of("bank_connection.consent_granted")] == [2]
    assert [(e["connectionId"], e["supersededById"]) for e in world.bus.of("bank_connection.superseded")] == [(older, connection)]

  async def test_answers_valid_again_for_a_row_awaiting_selection_and_the_consent_over_as_its_own_code(self, world: World) -> None:
    world.use(poll_consent_signing=ConsentOverError("over"))
    connection = await world.add(
      status="pending_selection", accounts_data=[stored(ledger_account="1930")], consent_attempt={"selection": {"listing_only": True}}
    )
    outcome = await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection})
    assert subset(outcome.data, {"state": "valid", "needs_second_consent": True})
    assert [(a["uid"], a["suggested_ledger_account"], a["matches_existing"], a["ledger_kept"]) for a in outcome.data["accounts"]] == [
      ("ACC003", "1930", None, True)
    ]
    await world.add()
    assert (await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection})).code == "BANK_CONSENT_OVER"
    assert (await service.poll_bank_feed_consent(world.ctx, {"connectionId": str(uuid4())})).code == "NOT_FOUND"

  async def test_saves_sveas_earlier_selection_when_the_second_consent_is_valid_and_answers_without_accounts(self, world: World) -> None:
    world.use(poll_consent_signing=valid(), accounts={"value": [bank_account(), bank_account("ACC001", PRIVATE_IBAN)]})
    connection = await svea_second(world, [choice("ACC003", "1930"), choice("ACC001", enabled=False)])
    outcome = await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection})
    assert subset(outcome.data, {"state": "valid", "status": "active", "consent_expires": "2027-03-29T21:59:59Z"})
    assert "accounts" not in outcome.data
    assert world.saves == [[saved("ACC003", "1930"), saved("ACC001", enabled=False)]]
    assert (await world.row())["status"] == "active"
    assert world.sync.calls == []

  async def test_ends_sveas_listing_consent_only_once_the_second_consent_is_valid_and_the_selection_saved(self, world: World) -> None:
    connect = world.use(poll_consent_signing=valid(), accounts={"value": [bank_account()]})
    connection = await svea_second(world, [choice("ACC003", "1930")], listing_consent_id="consent-1")
    assert subset((await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection})).data, {"state": "valid", "status": "active"})
    assert connect.revoked == ["consent-1"]

    # A selection that cannot be saved keeps the listing consent alive.
    await svea_second(world, [choice("ACC003", "1930")], listing_consent_id="consent-1")
    world.save_error = Exception("BANK_CONFIGURATION_CHANGED")
    outcome = await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection})
    assert (outcome.ok, outcome.code) == (False, "BANK_CONFIGURATION_CHANGED")
    assert connect.revoked == ["consent-1"]

  @pytest.mark.parametrize("second_uid", [pytest.param("ACC003", id="leaves out the account not chosen"), pytest.param("ACC903", id="an id of its own")])
  async def test_saves_sveas_earlier_selection_when_the_second_consent(self, world: World, second_uid: str) -> None:
    world.use(poll_consent_signing=valid(), accounts={"value": [bank_account(second_uid)]})
    # Svea lists the företagskonto and its card account (no IBAN); the picker sends both, the card account unticked. The second
    # consent names the chosen account by IBAN, so the card account cannot be one of its accounts.
    listed = [stored(), stored("ACC001", None, enabled=False, name="SVEA_MQ_Debit_B2B")]
    connection = await svea_second(world, [choice("ACC003", "1930"), choice("ACC001", enabled=False)], listed, listing_consent_id="consent-1")
    outcome = await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection})
    assert subset(outcome.data, {"state": "valid", "status": "active"})
    assert world.saves == [[saved(second_uid, "1930")]]

  async def test_shows_sveas_picker_again_saving_nothing_when_the_second_consent_leaves_out_a_chosen_account(self, world: World) -> None:
    connect = world.use(poll_consent_signing=valid(), accounts={"value": [bank_account("ACC903")]})
    connection = await svea_second(
      world, [choice("ACC003", "1930"), choice("ACC001", "1931")], [stored(), stored("ACC001", PRIVATE_IBAN)], listing_consent_id="consent-1"
    )
    outcome = await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection})
    assert subset(outcome.data, {"state": "valid", "status": "pending_selection", "needs_second_consent": False})
    assert [(a["uid"], a["suggested_ledger_account"]) for a in outcome.data["accounts"]] == [("ACC903", "1930")]
    assert world.saves == []
    assert connect.revoked == []

  async def test_leaves_sveas_unticked_card_account_off_when_the_second_consent_gives_its_id_to_another_account(self, world: World) -> None:
    # The chosen account (no ledger picked) is renumbered and the card account, unticked, now carries the chosen account's old
    # id.
    accounts = [bank_account("ACC903"), bank_account("ACC003", None, name="SVEA_MQ_Debit_B2B")]
    world.use(poll_consent_signing=valid(), accounts={"value": accounts})
    listed = [stored(), stored("ACC001", None, enabled=False, name="SVEA_MQ_Debit_B2B")]
    connection = await svea_second(world, [choice("ACC003"), choice("ACC001", enabled=False)], listed, listing_consent_id="consent-1")
    outcome = await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection})
    assert subset(outcome.data, {"state": "valid", "status": "active"})
    assert [a["uid"] for a in world.saves[0] if a["enabled"]] == ["ACC903"]

  async def test_keeps_each_currencys_choice_when_sveas_second_consent_lists_one_iban_in_two_currencies(self, world: World) -> None:
    world.use(poll_consent_signing=valid(), accounts={"value": [bank_account("ACC903"), bank_account("ACC904", currency="EUR")]})
    listed = [stored(), stored("ACC004", currency="EUR")]
    connection = await svea_second(world, [choice("ACC003", "1930"), choice("ACC004", "1931")], listed, listing_consent_id="consent-1")
    outcome = await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection})
    assert subset(outcome.data, {"state": "valid", "status": "active"})
    assert world.saves == [[saved("ACC903", "1930"), saved("ACC904", "1931", currency="EUR")]]

  async def test_hands_over_the_enable_banking_row_reading_sveas_chosen_account_even_with_the_switchs_row_lost_on_the_way(self, world: World) -> None:
    world.use(poll_consent_signing=valid(), accounts={"value": [bank_account()]})
    old = await world.enable_banking([stored("eb-1")])
    # An attempt written before the fix names the switch's row under `selection` alone: finalize keeps no
    # replace_connection_id.
    connection = await svea_second(world, [choice("ACC003", "1930")], replaced=old)
    outcome = await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection})
    assert subset(outcome.data, {"state": "valid", "status": "active"})
    assert (await world.row())["consent_attempt"] is None or "replace_connection_id" not in str((await world.row())["consent_attempt"])
    replaced = await world.row(old)
    assert (replaced["status"], str(replaced["superseded_by"])) == ("revoked", connection)


@pytest.mark.asyncio
async def test_the_sparbank_behind_a_connection_rides_with_the_party_on_every_call(world: World) -> None:
  connect = world.use(poll_consent_signing=valid("2027-04-10"))
  party = {"bic": "SWEDSESS", "affiliatedAspspId": "08999"}
  connection = await world.add(affiliated_aspsp_id="08999", bank_name="Sparbanken Nord")
  assert (await service.poll_bank_feed_consent(world.ctx, {"connectionId": connection, "signer": SIGNER})).data["state"] == "valid"
  assert subset(connect.of("poll_consent_signing")[0]["party"], party)
  assert subset(connect.of("accounts")[0]["party"], party)
  assert connect.of("accounts")[0]["consentId"] == "consent-1"

  await world.add(status="active", affiliated_aspsp_id="08999")
  assert (await service.disconnect_bank_feed_connection(world.ctx, connection)).data == {"connection_id": connection}
  ended = connect.of("revoke_consent")
  assert [e["consentId"] for e in ended] == ["consent-1"]
  assert subset(ended[0]["party"], party)
