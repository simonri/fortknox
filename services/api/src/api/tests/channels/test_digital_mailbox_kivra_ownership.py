"""Port of src/lib/digital-mailboxes/__tests__/kivra-ownership.test.ts, against real companies, members and connections. The proof
itself (bankIdSignatoryProof) is company_lookup's, a stub: here it is answered per person, and the cases of what counts as one wait for
it. PostgREST's pages have no counterpart, so the two paging cases keep what they were about: every holder and every member counts."""

import json
from collections.abc import Sequence
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.auth.bankid import encrypt_personal_number, hash_personal_number
from api.common.logger import create_logger
from api.company_lookup import service as company_lookup
from api.models.user import User
from api.notifications.digital_mailboxes import connect, connections, providers
from api.settings import settings
from api.tests.fixtures.pg import insert_company_member, insert_user
from api.tests.invoicing.conftest import upsert_settings
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORG = "4420059208"
EVENT = {"companyKey": "ck-company", "vatNumber": f"SE{ORG}01"}
ONBOARDING = "https://example.test/kivra"


class Kivra:
  """Kivra's receiver, which lists the company under `company_key`."""

  def __init__(self) -> None:
    self.company_key: str | None | Exception = "ck-company"
    self.asked: list[str] = []
    self.provider = {"receiver": self, "sender": None, "config": {"onboardingUrl": ONBOARDING, "webhookSecret": "whsec"}}

  async def find_company_key(self, org_number: str) -> str | None:
    self.asked.append(org_number)
    if isinstance(self.company_key, Exception):
      raise self.company_key
    return self.company_key


class Register:
  """bankIdSignatoryProof: 'signs' and 'other' have a BankID login with register roles, only 'signs' a position that signs."""

  def __init__(self) -> None:
    self.people: dict[str, str] = {}
    self.asked: list[list[str]] = []

  async def __call__(self, _session: AsyncSession, user_ids: Sequence[str], org_number: str) -> str:
    assert org_number == ORG
    self.asked.append(list(user_ids))
    known = [self.people[user_id] for user_id in user_ids if user_id in self.people]
    return "proven" if "signs" in known else "not_signatory" if known else "no_bankid"


@pytest.fixture
def log() -> Any:
  return structlog.get_logger("test")


@pytest.fixture(autouse=True)
def kivra(monkeypatch: pytest.MonkeyPatch) -> Kivra:
  kivra = Kivra()
  monkeypatch.setattr(providers, "get_digital_mailbox_providers", lambda: {"kivra": kivra.provider})
  monkeypatch.setattr(providers.settings, "DIGITAL_MAILBOX_COMPANY_IDS", "*")
  return kivra


@pytest.fixture
def register(monkeypatch: pytest.MonkeyPatch) -> Register:
  register = Register()
  monkeypatch.setattr(company_lookup, "bankid_signatory_proof", register)
  return register


async def company_of(session: AsyncSession, owner: UUID, org_number: str, **columns: Any) -> UUID:
  company_id = await make_company(session, owner, active=False)
  await upsert_settings(session, company_id, owner, company_name="Bolaget AB", org_number=org_number, **columns)
  return company_id


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  return await company_of(session, user.id, ORG)


async def waiting(session: AsyncSession, company_id: UUID, connected_by: UUID | None) -> connections.Connection:
  patch = {"receive_state": "pending", "receive_since": "2026-10-01T00:00:00Z", "receive_connected_at": "2026-10-31T00:00:00Z"}
  return await connections.upsert_connection(session, company_id, "kivra", {**patch, "receive_connected_by": connected_by})


async def rows(session: AsyncSession) -> list[dict[str, Any]]:
  return [dict(row) for row in (await session.execute(text("SELECT * FROM digital_mailbox_connections"))).mappings()]


class TestConnectKivraReceive:
  """The admin must be a firmatecknare of the org number."""

  async def test_refuses_an_admin_with_no_bankid_login_before_anything_is_written_or_kivra_is_asked(
    self, session: AsyncSession, company: UUID, user: User, kivra: Kivra, register: Register, log: Any
  ) -> None:
    outcome = await connect.connect_kivra_receive(session, company_id=company, user_id=user.id, log=log)
    assert outcome == {"ok": False, "code": "DIGITAL_MAILBOX_SIGNATORY_BANKID_REQUIRED"}
    assert await rows(session) == []
    assert kivra.asked == []

  @pytest.mark.needs_stub("api.company_lookup.service.bankid_signatory_proof")
  @pytest.mark.parametrize(
    ("org_number", "positions", "confirmed", "read_at", "code"),
    [
      pytest.param(ORG, ["LE"], None, "2026-11-01", "DIGITAL_MAILBOX_SIGNATORY_BANKID_REQUIRED", id="its address was never confirmed"),
      pytest.param(ORG, ["LE"], "2026-09-01", "2026-08-01", "DIGITAL_MAILBOX_SIGNATORY_BANKID_REQUIRED", id="roles read before it was linked"),
      pytest.param("5560125790", ["LE", "VD"], "2026-09-01", "2026-11-01", "DIGITAL_MAILBOX_NOT_SIGNATORY", id="listed for another company only"),
      pytest.param(ORG, ["SU", "REV"], "2026-09-01", "2026-11-01", "DIGITAL_MAILBOX_NOT_SIGNATORY", id="a suppleant or revisor"),
    ],
  )
  async def test_refuses_a_bankid_login_that_proves_no_signatory(
    self,
    session: AsyncSession,
    company: UUID,
    user: User,
    log: Any,
    monkeypatch: pytest.MonkeyPatch,
    org_number: str,
    positions: list[str],
    confirmed: str | None,
    read_at: str,
    code: str,
  ) -> None:
    monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", "a" * 64)
    await bankid_login(session, user.id)
    await session.execute(
      text("UPDATE bankid_identities SET linked_at = '2026-09-01', email_verified_at = CAST(CAST(:at AS text) AS timestamptz)"), {"at": confirmed}
    )
    roles = [{"companyRegistrationNumber": org_number, "positionTypes": positions, "positionDescriptions": [], "positionEnd": None}]
    await session.execute(
      text("INSERT INTO bankid_enrichment (user_id, company_roles, updated_at) VALUES (:u, CAST(:roles AS jsonb), CAST(CAST(:at AS text) AS timestamptz))"),
      {"u": user.id, "roles": json.dumps(roles), "at": read_at},
    )
    assert await connect.connect_kivra_receive(session, company_id=company, user_id=user.id, log=log) == {"ok": False, "code": code}
    assert await rows(session) == []

  async def test_refuses_a_bankid_login_that_signs_for_nothing_here(
    self, session: AsyncSession, company: UUID, user: User, register: Register, log: Any
  ) -> None:
    register.people[str(user.id)] = "other"
    outcome = await connect.connect_kivra_receive(session, company_id=company, user_id=user.id, log=log)
    assert outcome == {"ok": False, "code": "DIGITAL_MAILBOX_NOT_SIGNATORY"}
    assert await rows(session) == []

  async def test_refuses_when_another_live_company_holds_the_same_org_number_in_whatever_form_it_is_stored(
    self, session: AsyncSession, company: UUID, user: User, kivra: Kivra, register: Register, log: Any
  ) -> None:
    register.people[str(user.id)] = "signs"
    await company_of(session, user.id, "16442005-9208")
    outcome = await connect.connect_kivra_receive(session, company_id=company, user_id=user.id, log=log)
    assert outcome == {"ok": False, "code": "DIGITAL_MAILBOX_ORG_NUMBER_SHARED"}
    assert await rows(session) == []
    assert kivra.asked == []

  async def test_connects_a_firmatecknare_when_the_other_holders_are_archived_or_the_demo_company(
    self, session: AsyncSession, user: User, kivra: Kivra, register: Register, log: Any
  ) -> None:
    register.people[str(user.id)] = "signs"
    company = await company_of(session, user.id, "442005-9208")
    archived = await company_of(session, user.id, ORG)
    await session.execute(text("UPDATE companies SET archived_at = '2026-10-01' WHERE id = :c"), {"c": archived})
    await company_of(session, user.id, ORG, is_sandbox=True)

    outcome = await connect.connect_kivra_receive(session, company_id=company, user_id=user.id, log=log)
    assert outcome["ok"] is True
    assert outcome["data"]["onboardingUrl"] is None
    connection = outcome["data"]["connection"]
    assert (connection["receive_state"], connection["account_ref"], connection["receive_connected_by"]) == ("active", "ck-company", str(user.id))
    assert kivra.asked == [ORG]
    # Connected already: answered as it is.
    again = await connect.connect_kivra_receive(session, company_id=company, user_id=user.id, log=log)
    assert again == {"ok": True, "data": {"connection": connection, "onboardingUrl": None}}
    assert kivra.asked == [ORG]

  async def test_waits_with_the_onboarding_link_until_kivra_lists_the_company_and_records_a_failed_lookup(
    self, session: AsyncSession, company: UUID, user: User, kivra: Kivra, register: Register, log: Any
  ) -> None:
    register.people[str(user.id)] = "signs"
    for answer, last_error in ((None, None), (RuntimeError("company lookup answered 503"), "company lookup answered 503")):
      kivra.company_key = answer
      outcome = await connect.connect_kivra_receive(session, company_id=company, user_id=user.id, log=log)
      assert (outcome["ok"], outcome["data"]["onboardingUrl"]) == (True, ONBOARDING)
      [row] = await rows(session)
      assert (row["receive_state"], row["receive_connected_by"], row["last_error"]) == ("pending", user.id, last_error)

  async def test_an_inbox_another_company_already_reads_stays_with_it(
    self, session: AsyncSession, company: UUID, user: User, register: Register, log: Any
  ) -> None:
    register.people[str(user.id)] = "signs"
    reader = await company_of(session, user.id, "5560125790")
    await connections.upsert_connection(session, reader, "kivra", {"receive_state": "active", "account_ref": "ck-company"})
    outcome = await connect.connect_kivra_receive(session, company_id=company, user_id=user.id, log=log)
    assert outcome["data"]["onboardingUrl"] == ONBOARDING
    row = await connections.get_connection(session, company, "kivra")
    assert row is not None
    assert (row["receive_state"], row["last_error"]) == ("pending", "Kivra-brevlådan läses redan av ett annat företag i Fortknox.")

  @pytest.mark.parametrize(
    ("columns", "code"),
    [
      ({"org_number": "8507099805"}, "DIGITAL_MAILBOX_SOLE_TRADER_UNSUPPORTED"),
      ({"org_number": None}, "DIGITAL_MAILBOX_ORG_NUMBER_MISSING"),
      ({"company_name": " "}, "DIGITAL_MAILBOX_ORG_NUMBER_MISSING"),
      ({"is_sandbox": True}, "DIGITAL_MAILBOX_SANDBOX"),
    ],
  )
  async def test_refuses_a_company_without_a_business_mailbox(
    self, session: AsyncSession, user: User, register: Register, log: Any, columns: dict[str, Any], code: str
  ) -> None:
    company = await make_company(session, user, active=False)
    await upsert_settings(session, company, user.id, **{"company_name": "Bolaget AB", "org_number": ORG, **columns})
    assert await connect.connect_kivra_receive(session, company_id=company, user_id=user.id, log=log) == {"ok": False, "code": code}
    assert register.asked == []


class TestOnKivraIntegrationCreated:
  """Kivra's activation binds only a proven, single holder. The webhook hands on a ported logger, as here."""

  @pytest.fixture
  def log(self) -> Any:
    return create_logger("test")

  async def test_binds_nobody_when_two_live_companies_hold_the_org_number_whoever_started_connecting(
    self, session: AsyncSession, company: UUID, register: Register, log: Any
  ) -> None:
    other_user = await insert_user(session)
    register.people[str(other_user)] = "signs"
    other = await company_of(session, other_user, "442005-9208")
    await waiting(session, other, other_user)
    assert await connect.on_kivra_integration_created(session, EVENT, log) is None
    assert [row["receive_state"] for row in await rows(session)] == ["pending"]

  async def test_binds_nobody_when_the_waiting_row_was_started_by_someone_who_is_not_a_firmatecknare(
    self, session: AsyncSession, company: UUID, user: User, register: Register, log: Any
  ) -> None:
    ceo = await insert_user(session)
    await insert_company_member(session, company, ceo)
    register.people = {str(ceo): "signs", str(user.id): "other"}
    await waiting(session, company, user.id)
    assert await connect.on_kivra_integration_created(session, EVENT, log) is None
    assert [row["receive_state"] for row in await rows(session)] == ["pending"]
    assert register.asked == [[str(user.id)]]

  async def test_binds_the_waiting_row_a_firmatecknare_started(self, session: AsyncSession, company: UUID, user: User, register: Register, log: Any) -> None:
    register.people[str(user.id)] = "signs"
    pending = await waiting(session, company, user.id)
    assert await connect.on_kivra_integration_created(session, EVENT, log) == str(company)
    [row] = await rows(session)
    assert (str(row["id"]), row["receive_state"], row["account_ref"]) == (pending["id"], "active", "ck-company")
    assert row["receive_since"].isoformat() == "2026-10-01T00:00:00+00:00"

  async def test_binds_an_activation_begun_at_kivra_when_a_member_of_the_one_holder_is_a_firmatecknare(
    self, session: AsyncSession, company: UUID, register: Register, log: Any
  ) -> None:
    ceo = await insert_user(session)
    await insert_company_member(session, company, ceo)
    register.people[str(ceo)] = "signs"
    assert await connect.on_kivra_integration_created(session, EVENT, log) == str(company)
    [row] = await rows(session)
    assert (row["company_id"], row["receive_state"], row["account_ref"], row["receive_connected_by"]) == (company, "active", "ck-company", None)
    assert row["receive_since"] is not None

  async def test_binds_nobody_for_an_activation_begun_at_kivra_when_no_member_proves_the_number(
    self, session: AsyncSession, company: UUID, register: Register, log: Any
  ) -> None:
    assert await connect.on_kivra_integration_created(session, EVENT, log) is None
    assert await rows(session) == []

  async def test_leaves_a_company_that_already_reads_the_inbox_as_it_is(
    self, session: AsyncSession, company: UUID, user: User, register: Register, log: Any
  ) -> None:
    await company_of(session, user.id, ORG)
    await connections.upsert_connection(session, company, "kivra", {"receive_state": "active", "account_ref": "ck-company"})
    before = await rows(session)
    assert await connect.on_kivra_integration_created(session, EVENT, log) == str(company)
    assert await rows(session) == before

  async def test_binds_nobody_for_a_number_it_cannot_read_or_that_no_company_holds(self, session: AsyncSession, register: Register, log: Any) -> None:
    for vat_number in (None, "DE123", "SE556012579001"):
      assert await connect.on_kivra_integration_created(session, {**EVENT, "vatNumber": vat_number}, log) is None
    assert register.asked == []


class TestActivatePendingKivra:
  """A waiting row activates only for a proven, single holder."""

  async def test_holds_back_a_row_whose_connector_is_not_a_firmatecknare_unchanged_and_without_asking_kivra(
    self, session: AsyncSession, company: UUID, user: User, kivra: Kivra, register: Register, log: Any
  ) -> None:
    row = await waiting(session, company, user.id)
    outcome = await connect.activate_pending_kivra(session, kivra.provider, row, ORG, log)
    assert outcome == {"ok": False, "code": "DIGITAL_MAILBOX_SIGNATORY_BANKID_REQUIRED"}
    assert kivra.asked == []
    assert await connections.get_connection(session, company, "kivra") == row

  async def test_does_not_count_a_connector_who_is_no_longer_a_member_of_the_company(
    self, session: AsyncSession, company: UUID, kivra: Kivra, register: Register, log: Any
  ) -> None:
    left = await insert_user(session)
    register.people[str(left)] = "signs"
    row = await waiting(session, company, left)
    outcome = await connect.activate_pending_kivra(session, kivra.provider, row, ORG, log)
    assert outcome == {"ok": False, "code": "DIGITAL_MAILBOX_SIGNATORY_BANKID_REQUIRED"}
    assert register.asked == [[]]
    assert kivra.asked == []

  async def test_activates_the_row_of_a_firmatecknare_once_kivra_lists_the_company(
    self, session: AsyncSession, company: UUID, user: User, kivra: Kivra, register: Register, log: Any
  ) -> None:
    register.people[str(user.id)] = "signs"
    outcome = await connect.activate_pending_kivra(session, kivra.provider, await waiting(session, company, user.id), ORG, log)
    assert outcome["ok"] is True
    assert (outcome["data"]["receive_state"], outcome["data"]["account_ref"]) == ("active", "ck-company")

  async def test_answers_no_row_while_kivra_does_not_list_the_company_yet(
    self, session: AsyncSession, company: UUID, user: User, kivra: Kivra, register: Register, log: Any
  ) -> None:
    kivra.company_key = None
    register.people[str(user.id)] = "signs"
    outcome = await connect.activate_pending_kivra(session, kivra.provider, await waiting(session, company, user.id), ORG, log)
    assert outcome == {"ok": True, "data": None}


class TestKivraOwnershipRefusal:
  async def test_finds_a_second_holder_of_the_number_among_companies_that_only_share_its_last_digits(
    self, session: AsyncSession, company: UUID, user: User, register: Register
  ) -> None:
    register.people[str(user.id)] = "signs"
    for lookalike in ("5500019208", "5500029208"):
      await company_of(session, user.id, lookalike)
    asked: dict[str, Any] = {"company_id": company, "org_number": ORG, "connected_by": user.id}
    assert await connect.kivra_ownership_refusal(session, **asked) is None
    await company_of(session, user.id, "442005-9208")
    assert await connect.kivra_ownership_refusal(session, **asked) == "DIGITAL_MAILBOX_ORG_NUMBER_SHARED"

  async def test_asks_the_proof_of_every_member_and_refuses_a_company_that_no_longer_holds_the_number(
    self, session: AsyncSession, company: UUID, user: User, register: Register
  ) -> None:
    signatory = await insert_user(session)
    await insert_company_member(session, company, signatory)
    register.people[str(signatory)] = "signs"
    asked: dict[str, Any] = {"company_id": company, "org_number": ORG, "connected_by": None}
    assert await connect.kivra_ownership_refusal(session, **asked) is None
    assert sorted(register.asked[0]) == sorted([str(user.id), str(signatory)])
    await upsert_settings(session, company, user.id, org_number="5560125790")
    assert await connect.kivra_ownership_refusal(session, **asked) == "DIGITAL_MAILBOX_ORG_NUMBER_SHARED"


async def test_kivras_deactivation_ends_the_rows_that_read_that_inbox(session: AsyncSession, company: UUID, user: User) -> None:
  await connections.upsert_connection(session, company, "kivra", {"receive_state": "active", "account_ref": "ck-company"})
  other = await company_of(session, user.id, "5560125790")
  await connections.upsert_connection(session, other, "kivra", {"receive_state": "active", "account_ref": str(uuid4())})
  assert await connect.on_kivra_integration_deleted(session, "ck-company") == 1
  assert await connect.on_kivra_integration_deleted(session, "ck-company") == 0
  states = {row["company_id"]: (row["receive_state"], row["receive_ended_at"] is None) for row in await rows(session)}
  assert states == {company: ("ended", False), other: ("active", True)}


async def bankid_login(session: AsyncSession, user_id: UUID) -> None:
  await session.execute(
    text("INSERT INTO bankid_identities (user_id, personal_number_hash, personal_number_enc) VALUES (:u, :h, :enc)"),
    {"u": user_id, "h": hash_personal_number("195001182046"), "enc": encrypt_personal_number("195001182046")},
  )
