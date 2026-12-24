"""Ports of src/lib/bank-feed/__tests__/party.test.ts (11) and psu-authoriser.test.ts (7): who the bank is asked for
(api.transactions.bank_feed_party) and Nordea's logon id (api.transactions.bank_feed_psu_authoriser).

The TS mocked the numbers on file and the stored PSU-ID; here they are real rows (payment_signers, bank_connection_psus)
under a test key, and the reads are counted."""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.auth.bankid_signer import remember_signer_personal_number
from api.auth.resource_psu import ConnectionPsuSource, remember_connection_psu
from api.models.user import User
from api.settings import settings
from api.tests.banking.conftest import insert_bank_connection
from api.tests.fixtures.pg import insert_user
from api.tests.tenancy.conftest import make_company
from api.transactions import bank_feed_party
from api.transactions.bank_feed_failure_text import OPEN_BANKING_GENERIC_FAILURE, consent_failure_text, is_permanent_consent_failure
from api.transactions.bank_feed_party import UNATTENDED_SIGNER, account_context_of, build_bank_feed_party, psu_type_of
from api.transactions.bank_feed_psu_authoriser import (
  NORDEA_BIC,
  PSU_AUTHORISER_ID_MISSING,
  normalize_psu_authoriser_id,
  psu_authoriser_id_for,
  takes_psu_authoriser_id,
)
from api.transactions.payments.order_request_signer import signer_from_request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

OWNER = "199001011239"
OTHER = "198001019879"
PARTY = {
  "orgNumber": "5595386219",
  "accountContext": "corporate",
  "bic": "SWEDSESS",
  "personalNumber": OWNER,
  "psuIpAddress": None,
  "psuUserAgent": None,
  "affiliatedAspspId": None,
}


def signer(number: str | None, ip: str | None = None, agent: str | None = None, **more: Any) -> dict[str, Any]:
  return {"personalNumber": number, "ipAddress": ip, "userAgent": agent, **more}


class World:
  def __init__(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.user = session, user.id
    self.company: UUID
    self.on_file: list[UUID] = []
    self.stored: list[Any] = []
    real_on_file, real_stored = bank_feed_party.signer_personal_number_on_file, bank_feed_party.stored_connection_psu

    async def on_file(session: AsyncSession, user_id: UUID) -> str | None:
      self.on_file.append(user_id)
      return await real_on_file(session, user_id)

    async def stored(session: AsyncSession, connection_id: UUID) -> Any:
      self.stored.append(connection_id)
      return await real_stored(session, connection_id)

    monkeypatch.setattr(bank_feed_party, "signer_personal_number_on_file", on_file)
    monkeypatch.setattr(bank_feed_party, "stored_connection_psu", stored)

  async def use_company(self, org_number: str | None, entity_type: str = "aktiebolag") -> None:
    self.company = await make_company(self.session, self.user, entity_type=entity_type, active=False)
    await self.session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": org_number, "c": self.company})

  async def person(self, number: str) -> UUID:
    """A user with `number` on file."""
    user_id = await insert_user(self.session)
    await remember_signer_personal_number(self.session, user_id, number)
    return user_id

  async def connection(self, number: str | None = None, source: ConnectionPsuSource = "typed") -> UUID:
    """A connection, its consent created with `number` when given."""
    connection_id = await insert_bank_connection(self.session, self.company, self.user, aggregator="open_payments", bic="SWEDSESS")
    await remember_connection_psu(self.session, connection_id=connection_id, company_id=self.company, personal_number=number, source=source)
    return connection_id

  async def build(self, signer: dict[str, Any] = UNATTENDED_SIGNER, **input_: Any) -> dict[str, Any]:
    base = {"companyId": self.company, "bic": "SWEDSESS", "affiliatedAspspId": None, "psuType": "business"}
    return await build_bank_feed_party(self.session, {**base, "signer": signer, **input_})

  async def number(self, signer: dict[str, Any] = UNATTENDED_SIGNER, **input_: Any) -> str | None:
    result = await self.build(signer, **input_)
    assert result["ok"]
    return result["party"]["personalNumber"]


@pytest_asyncio.fixture
async def world(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", "ab" * 32)
  world = World(session, user, monkeypatch)
  await world.use_company("559538-6219")
  return world


def test_the_account_context_and_the_stored_psu_type_name_each_other() -> None:
  assert [account_context_of(t) for t in ("personal", "business", None)] == ["private", "corporate", "corporate"]
  assert [psu_type_of("private"), psu_type_of("corporate")] == ["personal", "business"]


@pytest.mark.asyncio
class TestBuildBankFeedParty:
  async def test_names_the_psu_on_an_unattended_read_from_the_owners_number_on_file(self, world: World) -> None:
    owner = await world.person(OWNER)
    assert await world.build(userId=owner) == {"ok": True, "source": "on_file", "party": PARTY}
    assert world.on_file == [owner]

  async def test_sends_the_psu_id_the_consent_was_created_with_on_every_later_call(self, world: World) -> None:
    owner, connection = await world.person(OWNER), await world.connection(OTHER, "signatory_link")
    assert await world.build(userId=owner, connectionId=connection) == {"ok": True, "source": "signatory_link", "party": {**PARTY, "personalNumber": OTHER}}
    assert (world.stored, world.on_file) == ([connection], [])

    # A person present: the stored number still leads, their IP and user agent go along.
    present = await world.build(signer("900101-1239", "203.0.113.1", "UA"), userId=owner, connectionId=connection)
    assert present["party"] == {**PARTY, "personalNumber": OTHER, "psuIpAddress": "203.0.113.1", "psuUserAgent": "UA"}

  async def test_keeps_the_fallbacks_when_nothing_is_stored_or_it_cannot_be_read(self, world: World) -> None:
    owner, connection = await world.person(OWNER), await world.connection()
    on_file = await world.build(userId=owner, connectionId=connection)
    assert (on_file["party"]["personalNumber"], on_file["source"]) == (OWNER, "on_file")
    typed = await world.build(signer("800101-9879"), userId=owner, connectionId=connection)
    assert (typed["party"]["personalNumber"], typed["source"]) == (OTHER, "typed")
    link = await world.build(signer("800101-9879", lookupOnFile=False), userId=owner, connectionId=connection)
    assert link["source"] == "signatory_link"

    unreadable = await world.connection(OTHER)
    await world.session.execute(text("UPDATE bank_connection_psus SET psu_id_enc = 'junk' WHERE connection_id = :c"), {"c": unreadable})
    assert await world.number(userId=owner, connectionId=unreadable) == OWNER

  async def test_carries_the_co_signers_own_number_on_their_authorisation(self, world: World) -> None:
    sender, connection = await world.person(OTHER), await world.connection(OTHER)
    own = signer("900101-1239", "203.0.113.9", "UA2", lookupOnFile=False)
    assert await world.number(own, userId=sender, connectionId=connection, coSigner=True) == OWNER
    assert world.stored == []

  async def test_a_typed_number_wins_over_the_one_on_file_and_none_only_when_nothing_is_known(self, world: World) -> None:
    owner = await world.person(OTHER)
    assert await world.number(signer("900101-1239", "203.0.113.1", "UA"), userId=owner) == OWNER
    assert world.on_file == []
    unknown = await world.build(userId=world.user)
    assert (unknown["party"]["personalNumber"], unknown["source"]) == (None, None)
    assert await world.number() is None

  async def test_never_looks_the_context_user_up_on_the_signatory_link(self, world: World) -> None:
    sender = await world.person(OWNER)
    link = {**UNATTENDED_SIGNER, "lookupOnFile": False}
    assert await world.number(link, userId=sender) is None
    refusal = {"ok": False, "outcome": {"ok": False, "code": "BANK_CONSENT_PERSONAL_NUMBER_REQUIRED"}}
    assert await world.build(link, userId=sender, requireSigner=True) == refusal
    assert world.on_file == []

  async def test_refuses_a_bankid_start_without_a_number_and_an_invalid_typed_one_by_name(self, world: World) -> None:
    code = "BANK_CONSENT_PERSONAL_NUMBER_REQUIRED"
    assert await world.build(userId=world.user, requireSigner=True) == {"ok": False, "outcome": {"ok": False, "code": code}}
    invalid = {"ok": False, "outcome": {"ok": False, "code": code, "details": {"reason": "invalid"}}}
    assert await world.build(signer("12345"), userId=world.user) == invalid

  async def test_needs_the_organisationsnummer_and_reads_the_private_context(self, world: World) -> None:
    personal = await world.build(psuType="personal", affiliatedAspspId="08999")
    assert personal["party"] == {**PARTY, "accountContext": "private", "affiliatedAspspId": "08999", "personalNumber": None}
    await world.use_company(None)
    refused = await world.build()
    assert (refused["ok"], refused["outcome"]["code"], refused["outcome"]["details"]["field"]) == (False, "BANK_CONSENT_ORG_NUMBER_MISSING", "org_number")

  async def test_opens_the_connection_for_a_personnummer_stored_with_its_century(self, world: World) -> None:
    await world.use_company("19121212-1212", "enskild_firma")
    result = await world.build(psuType="personal", userId=world.user)
    assert (result["party"]["orgNumber"], result["party"]["accountContext"]) == ("1212121212", "private")

  async def test_names_the_owner_of_an_enskild_firmas_private_account_not_the_consultant(self, world: World) -> None:
    # The consultant's own BankID login is on file; the owner scans the QR.
    consultant = await world.person(OTHER)
    await world.use_company("900101-1239", "enskild_firma")
    start = await world.build(signer(None, "203.0.113.1", "UA"), psuType="personal", userId=consultant, requireSigner=True)
    assert (start["ok"], start["source"]) == (True, "on_file")
    assert {k: start["party"][k] for k in ("orgNumber", "accountContext", "personalNumber")} == {
      "orgNumber": "9001011239",
      "accountContext": "private",
      "personalNumber": OWNER,
    }
    assert world.on_file == []

    # A typed number and the number the consent was created with still lead; a co-signer carries their own.
    assert await world.number(signer("800101-9879"), psuType="personal", userId=consultant) == OTHER
    stored = await world.connection(OTHER)
    assert await world.number(psuType="personal", userId=world.user, connectionId=stored) == OTHER
    assert await world.number(psuType="personal", userId=consultant, connectionId=stored, coSigner=True) == OTHER
    assert world.on_file == [consultant]

    # The firm's corporate agreement, and an aktiebolag, keep the person's own number.
    assert await world.number(userId=consultant) == OTHER
    await world.use_company("559538-6219")
    assert await world.number(psuType="personal", userId=consultant) == OTHER

  async def test_names_the_missing_organisationsnummer_when_the_stored_one_is_no_number(self, world: World) -> None:
    owner = await world.person(OWNER)
    await world.use_company("11223344556")
    assert await world.build(userId=owner, requireSigner=True) == {
      "ok": False,
      "outcome": {"ok": False, "code": "BANK_CONSENT_ORG_NUMBER_MISSING", "details": {"field": "org_number", "reason": "missing"}},
    }
    # Refused before the signer is looked up: nothing about the person is read for a company the bank cannot be asked about.
    assert world.on_file == []

  async def test_carries_the_typed_logon_id_for_a_nordea_consent_and_no_key_without_one(self, world: World) -> None:
    def typed(logon: str | None) -> dict[str, Any]:
      return signer(OWNER, "203.0.113.1", "UA", psuAuthoriserId=logon)

    with_id = await world.build(typed(" corp-user-1 "), bic=NORDEA_BIC)
    assert {k: with_id["party"][k] for k in ("bic", "personalNumber", "psuAuthoriserId")} == {
      "bic": "NDEASESS",
      "personalNumber": OWNER,
      "psuAuthoriserId": "corp-user-1",
    }
    assert "psuAuthoriserId" not in (await world.build(typed(None), bic=NORDEA_BIC))["party"]
    assert "psuAuthoriserId" not in (await world.build(bic=NORDEA_BIC))["party"]

  async def test_never_sends_it_to_another_bank_and_refuses_a_malformed_one_for_nordea_by_name(self, world: World) -> None:
    assert "psuAuthoriserId" not in (await world.build(signer(OWNER, psuAuthoriserId="corp-user-1")))["party"]
    assert await world.build(signer(OWNER, psuAuthoriserId="not valid"), bic=NORDEA_BIC) == {
      "ok": False,
      "outcome": {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": "psu_authoriser_id", "reason": "invalid"}},
    }


class TestWhichBankTakesTheLogonId:
  def test_is_nordea_by_bic_first_by_name_where_only_the_name_is_known(self) -> None:
    taken = [{"bic": "NDEASESS"}, {"bic": " ndeasess "}, {"name": "Nordea"}, {"bic": None, "name": "Nordea Bank Abp"}]
    assert [takes_psu_authoriser_id(bank) for bank in taken] == [True] * 4
    others = [{"bic": "SWEDSESS", "name": "Nordea"}, {"name": "Svea Bank"}, {"bic": None, "name": None}]
    assert [takes_psu_authoriser_id(bank) for bank in others] == [False] * 3

  def test_reads_what_was_typed_trimmed_empty_as_none_refused_outside_the_format(self) -> None:
    assert normalize_psu_authoriser_id("  ab-12_CD ") == {"ok": True, "value": "ab-12_CD"}
    assert normalize_psu_authoriser_id("   ") == {"ok": True, "value": None}
    assert normalize_psu_authoriser_id(None) == {"ok": True, "value": None}
    assert normalize_psu_authoriser_id("x" * 64) == {"ok": True, "value": "x" * 64}
    assert [normalize_psu_authoriser_id(raw) for raw in ("x" * 65, "ab cd", "åsa")] == [{"ok": False}] * 3

  def test_drops_the_value_for_any_bank_but_nordea_malformed_or_not(self) -> None:
    assert psu_authoriser_id_for("NDEASESS", "user-1") == {"ok": True, "value": "user-1"}
    assert psu_authoriser_id_for("NDEASESS", "a b") == {"ok": False}
    dropped = [("SWEDSESS", "user-1"), ("SWEDSESS", "a b"), (None, "user-1")]
    assert [psu_authoriser_id_for(*case) for case in dropped] == [{"ok": True, "value": None}] * 3


def test_the_request_signer_takes_the_logon_id_and_leaves_the_key_out_when_nothing_was_typed() -> None:
  request = Request({"type": "http", "headers": [(b"x-forwarded-for", b"203.0.113.1, 10.0.0.1"), (b"user-agent", b"UA")]})
  assert signer_from_request(request, OWNER, " corp-user-1 ") == signer(OWNER, "203.0.113.1", "UA", psuAuthoriserId="corp-user-1")
  assert "psuAuthoriserId" not in signer_from_request(request, None, "  ")
  assert "psuAuthoriserId" not in signer_from_request(request, None)


def test_the_refusal_for_a_missing_logon_id_asks_for_it_and_is_not_permanent() -> None:
  failure = consent_failure_text(PSU_AUTHORISER_ID_MISSING)
  assert failure.sv == "Nordea Corporate Netbank behöver ert inloggnings-ID. Fyll i det och försök igen."
  assert failure != OPEN_BANKING_GENERIC_FAILURE
  assert not is_permanent_consent_failure(PSU_AUTHORISER_ID_MISSING)
