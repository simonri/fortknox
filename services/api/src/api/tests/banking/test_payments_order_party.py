"""Ports of src/lib/payments/orders/__tests__/psu-authoriser-party.test.ts (4) and psu-continuity.test.ts (5): who pays and who signs on
every call to the bank (api.transactions.payments.order_party). The numbers on file and the PSU-ID kept for a signing are real rows
(payment_signers, payment_batch_psus) under a test key."""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.auth.bankid_signer import remember_signer_personal_number
from api.auth.resource_psu import remember_batch_psu
from api.models.user import User
from api.settings import settings
from api.tests.banking.conftest import insert_cash_account
from api.tests.banking.payment_order_world import PAYMENT_ID, PRODUCT, PaymentOrderWorld
from api.tests.banking.payment_provider_fake import Provider
from api.transactions.payments.initiation_connect import to_connector_party
from api.transactions.payments.order_lifecycle import resolve_order
from api.transactions.payments.order_party import build_party_context
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SIGNER, KEPT_PSU, ON_FILE = "199001011239", "198001019879", "191212121212"
PRESENT = {"ipAddress": "203.0.113.10", "userAgent": "UA"}
CONFIRMED = {"outcome": "cancelled", "providerStatus": "CANC"}


class World(PaymentOrderWorld):
  async def org(self, number: str | None) -> None:
    await self.session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": number, "c": self.company})

  async def party(self, bic: str, authoriser: str | None = None, **options: Any) -> dict[str, Any]:
    signer = {"personalNumber": SIGNER, "ipAddress": "203.0.113.1", "userAgent": "UA", "psuAuthoriserId": authoriser}
    return await build_party_context(self.ctx, {"debtor_snapshot": {"bic": bic}}, signer, **options)

  async def kept(self, psu: str | None, ip: str | None = "198.51.100.7") -> UUID:
    """A payment at the bank whose signing keeps the PSU-ID and the address it was started from."""
    order = await self.waiting()
    batch = (await self.row(order))["batch_id"]
    await remember_batch_psu(self.session, batch_id=batch, company_id=self.company, personal_number=psu, ip_address=ip)
    return order

  def party_sent(self, bank: Provider, call: str) -> dict[str, Any]:
    [(party, payment_id, product)] = bank.asked(call)
    assert (payment_id, product) == (PAYMENT_ID, PRODUCT)
    return {key: party[key] for key in ("signerPersonalNumber", "psuIpAddress", "psuUserAgent")}


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", "ab" * 32)
  world = World(session, company, user, await insert_cash_account(session, company), monkeypatch)
  await world.org("5595386219")
  return world


class TestThePaymentPartyAndTheNordeaLogonId:
  async def test_carries_the_typed_logon_id_for_a_nordea_debtor_account_and_no_key_without_one(self, world: World) -> None:
    with_id = await world.party("NDEASESS", " corp-user-1 ", require_signer=True)
    assert (with_id["ok"], with_id["storedPsu"]) == (True, False)
    assert with_id["ctx"] == {
      "companyId": world.company,
      "companyOrgNumber": "5595386219",
      "accountContext": "corporate",
      "debtorBic": "NDEASESS",
      "affiliatedAspspId": None,
      "signerPersonalNumber": SIGNER,
      "psuIpAddress": "203.0.113.1",
      "psuUserAgent": "UA",
      "psuAuthoriserId": "corp-user-1",
    }
    assert "psuAuthoriserId" not in (await world.party("NDEASESS"))["ctx"]

  async def test_never_sends_it_from_another_bank_and_refuses_a_malformed_one_at_nordea_by_name(self, world: World) -> None:
    assert "psuAuthoriserId" not in (await world.party("ESSESESS", "corp-user-1"))["ctx"]
    refused = await world.party("NDEASESS", "a;b")
    assert (refused["ok"], refused["outcome"].code) == (False, "VALIDATION_ERROR")
    assert refused["outcome"].details == {"field": "psu_authoriser_id", "reason": "invalid"}


class TestThePaymentPartyAndTheCompanysOrganisationsnummer:
  """crm#1206."""

  async def test_sends_an_enskild_firmas_personnummer_stored_with_its_century_as_the_ten_digits_the_contract_takes(self, world: World) -> None:
    await world.org("19121212-1212")
    built = await world.party("ESSESESS")
    assert built["ctx"]["companyOrgNumber"] == "1212121212"
    assert to_connector_party(built["ctx"])["orgNumber"] == "1212121212"

  @pytest.mark.parametrize("number", [None, "11223344556"])
  async def test_names_the_missing_number_instead_of_the_generic_validation_error(self, world: World, number: str | None) -> None:
    await world.org(number)
    refused = await world.party("ESSESESS")
    assert (refused["ok"], refused["outcome"].code) == (False, "PAYMENT_ORG_NUMBER_MISSING")
    assert refused["outcome"].details == {"field": "org_number", "reason": "missing"}


class TestTheSignersNumber:
  """Read off the source: no case of the TS suites covers these."""

  async def test_a_signing_needs_one_a_malformed_one_is_refused_and_the_link_never_reads_the_senders(self, world: World) -> None:
    order, base = {"debtor_snapshot": {"bic": "ESSESESS"}}, {"ipAddress": None, "userAgent": None}
    malformed = await build_party_context(world.ctx, order, {**base, "personalNumber": "123"})
    assert (malformed["outcome"].code, malformed["outcome"].details) == ("PAYMENT_SIGNER_PERSONAL_NUMBER_REQUIRED", {"reason": "invalid"})
    nobody = {**base, "personalNumber": None}
    assert (await build_party_context(world.ctx, order, nobody, require_signer=True))["outcome"].code == "PAYMENT_SIGNER_PERSONAL_NUMBER_REQUIRED"
    await remember_signer_personal_number(world.session, world.user, ON_FILE)
    assert (await build_party_context(world.ctx, order, nobody, require_signer=True))["ctx"]["signerPersonalNumber"] == ON_FILE
    on_link = await build_party_context(world.ctx, order, {**nobody, "lookupOnFile": False}, require_signer=True)
    assert on_link["outcome"].code == "PAYMENT_SIGNER_PERSONAL_NUMBER_REQUIRED"


class TestAPersonActingOnAPaymentTheBankHolds:
  async def test_cancels_with_the_psu_id_the_payment_was_created_with_their_own_ip_and_user_agent_along(self, world: World) -> None:
    await remember_signer_personal_number(world.session, world.user, ON_FILE)
    bank, order = world.bank(cancel_payment=CONFIRMED), await world.kept(KEPT_PSU)
    outcome = await world.cancel(order, signer=PRESENT)
    assert (outcome.ok, outcome.data) == (True, {"cancelled": True, "status": "cancelled"})
    # The kept number stands in for the one on file; the person's own address is sent, never the kept one.
    assert world.party_sent(bank, "cancel_payment") == {"signerPersonalNumber": KEPT_PSU, "psuIpAddress": "203.0.113.10", "psuUserAgent": "UA"}

  async def test_falls_back_to_the_persons_number_on_file_when_nothing_is_kept_for_the_signing(self, world: World) -> None:
    await remember_signer_personal_number(world.session, world.user, ON_FILE)
    bank, order = world.bank(cancel_payment=CONFIRMED), await world.kept(None)
    await world.cancel(order, signer=PRESENT)
    assert world.party_sent(bank, "cancel_payment")["signerPersonalNumber"] == ON_FILE

  async def test_asks_the_bank_about_a_stranded_payment_with_the_same_psu_id_before_a_person_may_settle_it(self, world: World) -> None:
    bank = world.bank(get_payment_state={"providerStatus": "RCVD", "status": "submitted", "messages": []})
    order = await world.kept(KEPT_PSU)
    outcome = await resolve_order(world.ctx, {"orderId": str(order), "resolution": "not_at_bank", "signer": PRESENT})
    assert (outcome.ok, outcome.code) == (False, "PAYMENT_ORDER_AT_BANK")
    assert world.party_sent(bank, "get_payment_state")["signerPersonalNumber"] == KEPT_PSU


class TestACancelNoPersonsRequestIsBehind:
  async def test_sends_the_psu_id_and_the_ip_address_the_signing_was_started_from(self, world: World) -> None:
    bank, order = world.bank(cancel_payment=CONFIRMED), await world.kept(KEPT_PSU)
    outcome = await world.cancel(order)
    assert (outcome.ok, outcome.data) == (True, {"cancelled": True, "status": "cancelled"})
    assert world.party_sent(bank, "cancel_payment") == {"signerPersonalNumber": KEPT_PSU, "psuIpAddress": "198.51.100.7", "psuUserAgent": None}

  async def test_sends_no_address_when_none_is_kept_never_a_guessed_one(self, world: World) -> None:
    bank, order = world.bank(cancel_payment=CONFIRMED), await world.kept(KEPT_PSU, ip=None)
    await world.cancel(order)
    assert world.party_sent(bank, "cancel_payment") == {"signerPersonalNumber": KEPT_PSU, "psuIpAddress": None, "psuUserAgent": None}
