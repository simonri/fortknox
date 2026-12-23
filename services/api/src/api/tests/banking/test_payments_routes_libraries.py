"""The cases of payments/__tests__/routes.test.ts that drive the bank payment libraries through their routes (42 with the
parametrized ones): approving, cancelling and resolving orders (lifecycle.ts, banking.api.15), the readiness, the
verification and the refusals of a dark installation (availability.ts and prepare.ts, banking.api.14; signing.ts,
banking.api.16) and the month's usage (usage.ts, banking.api.17).

Those libraries are stubs, so every case waits for its owner (needs_stub). The orders are real rows and the bank is
`Provider`, put where the registry answers it: adapt its method names and PaymentProviderError to provider.ts's port."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.companies import capabilities
from api.models.user import User
from api.settings import settings
from api.tests.banking.conftest import insert_bank_connection, insert_cash_account
from api.tests.banking.payment_order_seed import insert_order
from api.tests.fixtures.payment_orders import create_order, insert_supplier_payment, move_order, seed_supplier_invoice
from api.tests.fixtures.pg import Seeded
from api.transactions.payments import initiation_provider
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORDER = "11111111-1111-4111-8111-111111111111"
BATCH = "44444444-4444-4444-8444-444444444444"
IBAN = "SE3550000000054910000003"

_PAYMENTS = "api.transactions.payments"
approve_stub = pytest.mark.needs_stub(f"{_PAYMENTS}.order_lifecycle.approve_payment_orders")
unapprove_stub = pytest.mark.needs_stub(f"{_PAYMENTS}.order_lifecycle.unapprove_payment_orders")
cancel_stub = pytest.mark.needs_stub(f"{_PAYMENTS}.order_lifecycle.cancel_payment_order")
resolve_stub = pytest.mark.needs_stub(f"{_PAYMENTS}.order_lifecycle.resolve_order")
readiness_stub = pytest.mark.needs_stub(f"{_PAYMENTS}.order_availability.get_payments_readiness")
verification_stub = pytest.mark.needs_stub(f"{_PAYMENTS}.order_availability.get_company_payment_verification")
prepare_stub = pytest.mark.needs_stub(f"{_PAYMENTS}.order_prepare.prepare_payment_orders")
signing_stub = pytest.mark.needs_stub(f"{_PAYMENTS}.order_signing.start_payment_signing")
usage_stub = pytest.mark.needs_stub(f"{_PAYMENTS}.usage.get_bank_payments_usage")


def code(res: httpx.Response) -> tuple[int, str]:
  return res.status_code, res.json()["error"]["code"]


def provider_error(message: str, error_code: str, retryable: bool, status: int | None = None) -> Exception:
  return initiation_provider.PaymentProviderError(message, error_code, retryable, status)  # type: ignore[attr-defined]


class Provider:
  """An Open Payments provider that answers what the test gives it and keeps what it was asked."""

  id = "open_payments"

  def __init__(self, **answers: Any) -> None:
    self.answers = answers
    self.calls: list[tuple[str, tuple[Any, ...]]] = []

  def is_available_for(self, _company_id: Any) -> bool:
    return True

  async def _answer(self, name: str, *args: Any) -> Any:
    self.calls.append((name, args))
    answer = self.answers[name]
    if isinstance(answer, Exception):
      raise answer
    return answer

  async def cancel_payment(self, *args: Any) -> Any:
    return await self._answer("cancel_payment", *args)

  async def get_payment_state(self, *args: Any) -> Any:
    return await self._answer("get_payment_state", *args)

  async def get_company_verification(self, *args: Any) -> Any:
    return await self._answer("get_company_verification", *args)

  def asked(self, name: str) -> list[tuple[Any, ...]]:
    return [args for called, args in self.calls if called == name]


class World:
  def __init__(self, session: AsyncSession, client: httpx.AsyncClient, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.client, self.company, self.user, self.monkeypatch = session, client, company, user, monkeypatch
    self.paid = True

  def register(self, provider: Provider | None) -> Provider | None:
    async def registered(_company_id: UUID) -> Provider | None:
      return provider

    self.monkeypatch.setattr(initiation_provider, "get_payment_initiation_provider", registered)
    return provider

  def bank(self, **answers: Any) -> Provider:
    provider = Provider(**answers)
    self.register(provider)
    return provider

  async def account(self, **columns: Any) -> UUID:
    return await insert_cash_account(self.session, self.company, **{"ledger_account": "1930", "iban": IBAN, "name": "Företagskonto", **columns})

  async def order(self, status: str = "draft", **options: Any) -> str:
    return await insert_order(self.session, self.company, self.user.id, await self.account(), day=20, status=status, **options)

  async def at_bank(self, status: str = "accepted") -> str:
    order = await self.order(status)
    await self.session.execute(
      text("UPDATE payment_orders SET provider_payment_product = 'swedish-giro', submitted_at = '2026-10-19T07:15:48Z' WHERE id = :id"), {"id": order}
    )
    return order

  async def row(self, order: Any) -> dict[str, Any]:
    return dict((await self.session.execute(text("SELECT * FROM payment_orders WHERE id = :id"), {"id": order})).mappings().one())

  async def cancel(self, order: Any, **body: Any) -> httpx.Response:
    return await self.client.post(f"/payments/orders/{order}/cancel", json=body)

  async def resolve(self, order: Any, **body: Any) -> httpx.Response:
    return await self.client.post(f"/payments/orders/{order}/resolve", json={"resolution": "not_at_bank", **body})


@pytest_asyncio.fixture
async def world(session: AsyncSession, client: httpx.AsyncClient, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  world = World(session, client, company, user, monkeypatch)
  monkeypatch.setattr(settings, "OPENPAYMENTS_COMPANY_IDS", "")

  async def has_capability(*_: Any, **__: Any) -> bool:
    return world.paid

  monkeypatch.setattr(capabilities, "has_capability", has_capability)
  await session.execute(text("UPDATE companies SET org_number = '5566778899' WHERE id = :c"), {"c": company})
  world.register(None)
  return world


class TestDarkInstallation:
  @readiness_stub
  async def test_availability_says_unavailable_and_lists_no_accounts(self, world: World) -> None:
    res = await world.client.get("/payments/availability")
    assert (res.status_code, res.json()["data"]) == (
      200,
      {
        "available": False,
        "reason": "no_provider",
        "provider": None,
        "accounts": [],
        "signer_known": False,
        "verification": None,
        "readiness": "unavailable",
      },
    )

  @pytest.mark.parametrize(
    ("method", "url", "body"),
    [
      pytest.param("POST", "/payments/orders", {"supplier_invoice_ids": [ORDER], "cash_account_id": BATCH}, marks=prepare_stub),
      pytest.param("POST", "/payments/signing", {"order_ids": [ORDER], "method": "qr"}, marks=signing_stub),
      pytest.param("POST", f"/payments/signing/{BATCH}/poll", {}, marks=signing_stub),
      pytest.param("POST", f"/payments/signing/{BATCH}/restart", {"method": "qr"}, marks=signing_stub),
      pytest.param("POST", f"/payments/signing/{BATCH}/second-signature", {"method": "qr"}, marks=signing_stub),
      pytest.param("GET", "/payments/verification", None, marks=verification_stub),
      pytest.param("POST", "/payments/verification", {}, marks=verification_stub),
    ],
  )
  async def test_answers_403_payments_unavailable(self, world: World, method: str, url: str, body: Any) -> None:
    assert code(await world.client.request(method, url, **({} if body is None else {"json": body}))) == (403, "PAYMENTS_UNAVAILABLE")


class TestBeforeTheBankHasThem:
  @approve_stub
  async def test_approve_answers_404_for_an_order_that_is_not_the_company(self, world: World) -> None:
    stranger = await create_order(world.session, await seed_supplier_invoice(world.session), "737.5")
    assert code(await world.client.post("/payments/orders/approve", json={"order_ids": [str(stranger.id)]})) == (404, "PAYMENT_ORDER_NOT_FOUND")

  @approve_stub
  async def test_approve_stops_on_a_changed_payee_until_a_person_confirms_it(self, world: World) -> None:
    order = await world.order()
    await world.session.execute(text("UPDATE payment_orders SET payee_check = 'changed' WHERE id = :id"), {"id": order})
    res = await world.client.post("/payments/orders/approve", json={"order_ids": [order]})
    assert code(res) == (409, "PAYMENT_ORDERS_PAYEE_CONFIRMATION_REQUIRED")
    assert (await world.row(order))["status"] == "draft"

  @approve_stub
  async def test_approves_a_draft_no_provider_needed_nothing_reaches_a_bank(self, world: World) -> None:
    order = await world.order()
    res = await world.client.post("/payments/orders/approve", json={"order_ids": [order]})
    assert (res.status_code, res.json()["data"]["approved"]) == (200, [order])
    row = await world.row(order)
    assert (row["status"], row["approved_by"]) == ("approved", world.user.id)

  @unapprove_stub
  async def test_unapproves_an_approved_order_back_to_draft(self, world: World) -> None:
    order = await world.order("approved")
    res = await world.client.post("/payments/orders/unapprove", json={"order_ids": [order]})
    assert (res.status_code, res.json()["data"]["unapproved"]) == (200, [order])
    row = await world.row(order)
    assert (row["status"], row["approved_by"], row["approved_at"]) == ("draft", None, None)

  @cancel_stub
  async def test_cancel_answers_404_for_an_unknown_order(self, world: World) -> None:
    assert code(await world.cancel(ORDER)) == (404, "PAYMENT_ORDER_NOT_FOUND")

  @cancel_stub
  async def test_cancels_a_draft_here_without_asking_a_bank(self, world: World) -> None:
    order = await world.order()
    res = await world.cancel(order)
    assert (res.status_code, res.json()["data"]) == (200, {"cancelled": True, "status": "cancelled"})
    row = await world.row(order)
    # Nothing came from a bank, so no provider status is written.
    assert (row["status"], row["cancelled_by"], row["provider_status"], row["provider_status_at"]) == ("cancelled", world.user.id, None, None)


@cancel_stub
class TestCancellingAnOrderTheBankMayHold:
  async def test_leaves_a_payment_whose_outcome_is_unknown_to_a_person_who_checked_the_online_bank(self, world: World) -> None:
    order = await world.order("submitted", provider_payment_id=None, outcome_unknown=True)
    assert code(await world.cancel(order)) == (409, "PAYMENT_CANCEL_CONFIRMATION_REQUIRED")
    assert (await world.row(order))["status"] == "submitted"

  async def test_never_cancels_an_order_whose_create_may_still_answer_whatever_the_body_claims(self, world: World) -> None:
    order = await world.order("submitted", provider_payment_id=None)
    assert code(await world.cancel(order, confirm_not_at_bank=True)) == (409, "PAYMENT_ORDER_CREATE_IN_PROGRESS")
    assert (await world.row(order))["status"] == "submitted"

  async def test_answers_a_provider_code_not_a_500_when_the_bank_cannot_be_reached_for_the_cancel(self, world: World) -> None:
    bank = world.bank(cancel_payment=provider_error("down", "SERVICE_UNAVAILABLE", True, 503))
    order = await world.at_bank()
    assert code(await world.cancel(order)) == (503, "PAYMENT_PROVIDER_UNAVAILABLE")
    [asked] = bank.asked("cancel_payment")
    assert asked[1:] == ("pay-20", "swedish-giro")

  @pytest.mark.parametrize(
    ("outcome", "status", "expected"),
    [
      ("needs_authorisation", 409, "PAYMENT_CANCEL_NEEDS_SIGNING"),
      ("too_late", 409, "PAYMENT_CANCEL_TOO_LATE"),
      ("not_cancelled", 502, "PAYMENT_CANCEL_NOT_CONFIRMED"),
    ],
  )
  async def test_cancels_nothing_when_the_bank_says_no_and_says_so(self, world: World, outcome: str, status: int, expected: str) -> None:
    world.bank(cancel_payment={"outcome": outcome, "providerStatus": "ACSP"})
    order = await world.at_bank()
    assert code(await world.cancel(order)) == (status, expected)
    assert (await world.row(order))["status"] == "accepted"

  async def test_says_an_unsigned_payment_the_bank_would_not_cancel_is_unsigned_not_too_late(self, world: World) -> None:
    world.bank(cancel_payment={"outcome": "too_late", "providerStatus": "RCVD", "unsigned": True})
    order = await world.at_bank("submitted")
    res = await world.cancel(order)
    assert code(res) == (409, "PAYMENT_CANCEL_UNSIGNED_REFUSED")
    assert "inte signerad" in res.json()["error"]["message"]
    assert (await world.row(order))["status"] == "submitted"

  async def test_releases_an_unsigned_payment_the_bank_will_not_cancel_only_on_release_unsigned(self, world: World) -> None:
    world.bank(cancel_payment={"outcome": "too_late", "providerStatus": "RCVD", "unsigned": True})
    await self.released(world)

  async def released(self, world: World) -> None:
    order = await world.at_bank("submitted")
    res = await world.cancel(order, release_unsigned=True)
    assert (res.status_code, res.json()["data"]) == (200, {"cancelled": True, "status": "cancelled", "released_unsigned": True})
    row = await world.row(order)
    assert (row["status"], row["cancelled_by"], row["provider_status"]) == ("cancelled", world.user.id, "RCVD")

  def refusing(self, world: World, provider_status: str, status: str) -> Provider:
    """crm#1757: the bank refused the cancel with an error, not an answer."""
    return world.bank(
      cancel_payment=provider_error("refused", "PAYMENT_REFUSED", False, 400),
      get_payment_state={"providerStatus": provider_status, "status": status, "messages": []},
    )

  async def test_an_error_says_an_unsigned_payment_is_unsigned_and_may_be_released_not_that_the_bank_did_not_accept_it(self, world: World) -> None:
    bank = self.refusing(world, "RCVD", "submitted")
    order = await world.at_bank("submitted")
    res = await world.cancel(order)
    assert code(res) == (409, "PAYMENT_CANCEL_UNSIGNED_REFUSED")
    error = res.json()["error"]
    assert (error["details"]["releasable"], error["details"]["provider_status"]) == (True, "RCVD")
    assert "inte signerad" in error["message"]
    assert "tog inte emot betalningen" not in error["message"]
    assert bank.asked("get_payment_state")[0][1:] == ("pay-20", "swedish-giro")
    assert (await world.row(order))["status"] == "submitted"

  async def test_an_error_releases_it_on_release_unsigned(self, world: World) -> None:
    self.refusing(world, "RCVD", "submitted")
    await self.released(world)

  async def test_an_error_leaves_a_signed_payment_as_it_is_and_points_to_the_online_bank_whatever_the_body_asks(self, world: World) -> None:
    self.refusing(world, "ACSP", "accepted")
    order = await world.at_bank()
    res = await world.cancel(order, release_unsigned=True)
    assert code(res) == (502, "PAYMENT_CANCEL_NOT_CONFIRMED")
    assert "internetbanken" in res.json()["error"]["message"]
    assert (await world.row(order))["status"] == "accepted"

  async def test_cancels_it_once_the_bank_confirms(self, world: World) -> None:
    world.bank(cancel_payment={"outcome": "cancelled", "providerStatus": "CANC"})
    order = await world.at_bank()
    res = await world.cancel(order)
    assert (res.status_code, res.json()["data"]) == (200, {"cancelled": True, "status": "cancelled"})
    row = await world.row(order)
    assert (row["status"], row["cancelled_by"], row["provider_status"]) == ("cancelled", world.user.id, "CANC")


@resolve_stub
class TestAPersonResolvingWhatTheBankCannot:
  async def test_answers_404_for_an_unknown_order(self, world: World) -> None:
    assert code(await world.resolve(ORDER)) == (404, "PAYMENT_ORDER_NOT_FOUND")

  async def test_never_resolves_an_order_whose_create_may_still_answer(self, world: World) -> None:
    order = await world.order("submitted", provider_payment_id=None)
    assert code(await world.resolve(order)) == (409, "PAYMENT_ORDER_CREATE_IN_PROGRESS")
    assert (await world.row(order))["status"] == "submitted"

  async def test_cancels_an_order_whose_outcome_is_unknown_on_the_word_of_the_person_signed_in(self, world: World) -> None:
    order = await world.order("submitted", provider_payment_id=None, outcome_unknown=True)
    res = await world.resolve(order)
    assert (res.status_code, res.json()["data"]) == (200, {"status": "cancelled"})
    row = await world.row(order)
    assert (row["status"], row["cancelled_by"]) == ("cancelled", world.user.id)

  async def test_asks_the_bank_first_about_a_payment_it_was_given_one_it_knows_is_cancelled_there_never_on_a_word(self, world: World) -> None:
    world.bank(get_payment_state={"providerStatus": "ACSP", "status": "accepted", "messages": []})
    order = await world.at_bank()
    assert code(await world.resolve(order)) == (409, "PAYMENT_ORDER_AT_BANK")
    assert (await world.row(order))["status"] == "accepted"

  @pytest.mark.parametrize("answer", ["not_found", "no_provider"])
  async def test_passes_on_what_the_bank_answered_not_found_or_no_provider_to_ask(self, world: World, answer: str) -> None:
    """The TS read p_bank_answer off the RPC call; the resolved order is what it decides."""
    if answer == "not_found":
      world.bank(get_payment_state=provider_error("gone", "PAYMENT_NOT_FOUND", False, 404))
    order = await world.at_bank()
    assert (await world.resolve(order)).status_code == 200
    assert (await world.row(order))["status"] == "cancelled"

  async def test_settles_an_order_the_person_confirms_paid_against_the_payment_row_they_name(self, world: World) -> None:
    invoice = await seed_supplier_invoice(world.session, seeded=Seeded(company_id=world.company, user_id=world.user.id, fiscal_period_id=uuid4()))
    order = await create_order(world.session, invoice, "737.5")
    await move_order(world.session, order.id, "submitted_unknown")
    short = await insert_supplier_payment(world.session, invoice, "100", None)
    mismatch = await world.resolve(order.id, resolution="paid", supplier_invoice_payment_id=str(short))
    assert code(mismatch) == (409, "PAYMENT_ORDER_PAYMENT_MISMATCH")
    paid = await insert_supplier_payment(world.session, invoice, "737.5", None)
    res = await world.resolve(order.id, resolution="paid", supplier_invoice_payment_id=str(paid))
    assert (res.status_code, res.json()["data"]) == (200, {"status": "executed"})
    assert (await world.row(order.id))["supplier_invoice_payment_id"] == paid


@usage_stub
async def test_usage_answers_the_months_payments_and_accounts_against_the_plan(world: World) -> None:
  first, second = await world.account(), await world.account(ledger_account="1931", iban=None)
  # The month is Stockholm's: 1 October starts at 22:00 UTC the day before.
  sent = [(first, "2026-09-30T22:00:00Z"), (first, "2026-10-10T08:00:00Z"), (second, "2026-10-31T22:59:00Z"), (first, "2026-09-30T21:59:00Z")]
  for day, (account, submitted_at) in enumerate(sent, start=1):
    order = await insert_order(world.session, world.company, world.user.id, account, day=day, status="submitted")
    await world.session.execute(text("UPDATE payment_orders SET submitted_at = :at WHERE id = :id"), {"id": order, "at": datetime.fromisoformat(submitted_at)})
  res = await world.client.get("/payments/usage?period=2026-10")
  assert res.status_code == 200
  data = res.json()["data"]
  assert (data["period"], data["payments_sent"], data["accounts_used"], data["extra_payments"]) == ("2026-10", 3, 2, 0)


class TestWithAProvider:
  async def bank_account(self, world: World, psu_type: str = "business") -> UUID:
    connection = await insert_bank_connection(world.session, world.company, world.user.id, bank_name="Swedbank")
    await world.session.execute(text("UPDATE bank_connections SET psu_type = :p WHERE id = :id"), {"p": psu_type, "id": connection})
    return await world.account(bank_connection_id=connection)

  async def store(self, world: World, **columns: Any) -> None:
    await world.session.execute(
      text("INSERT INTO company_payment_verifications (company_id, status, valid_until, checked_at) VALUES (:c, :status, :valid_until, :checked_at)"),
      {"c": world.company, **columns},
    )

  async def stored(self, world: World) -> tuple[str, str | None] | None:
    row = (
      await world.session.execute(text("SELECT status, valid_until::text FROM company_payment_verifications WHERE company_id = :c"), {"c": world.company})
    ).one_or_none()
    return None if row is None else (row[0], row[1])

  async def availability(self, world: World) -> dict[str, Any]:
    res = await world.client.get("/payments/availability")
    assert res.status_code == 200
    return res.json()["data"]

  @readiness_stub
  async def test_availability_lists_the_company_accounts_and_whether_each_can_pay(self, world: World) -> None:
    world.bank(get_company_verification={"status": "valid", "validUntil": None})
    sek = await self.bank_account(world)
    usd = await world.account(ledger_account="1931", name="Valutakonto", iban=None, currency="USD")
    data = await self.availability(world)
    assert (data["available"], data["provider"]) == (True, "open_payments")
    assert {a["id"]: a["payable"] for a in data["accounts"]} == {str(sek): True, str(usd): False}

  @readiness_stub
  async def test_answers_ready_from_a_fresh_stored_valid_record_without_asking_the_provider(self, world: World) -> None:
    bank = world.bank()
    await self.bank_account(world)
    await self.store(world, status="valid", valid_until=(datetime.now(UTC) + timedelta(days=9000)).date(), checked_at=datetime.now(UTC))
    data = await self.availability(world)
    assert (data["available"], data["readiness"], data["verification"]["state"], data["verification"]["status"]) == (True, "ready", "valid", "valid")
    assert data["accounts"][0]["account_context"] == "corporate"
    assert bank.asked("get_company_verification") == []

  @readiness_stub
  async def test_answers_verification_needed_when_nothing_is_on_file_and_the_provider_says_not_verified_and_stores_it(self, world: World) -> None:
    world.bank(get_company_verification={"status": "invalid", "validUntil": None})
    await self.bank_account(world)
    data = await self.availability(world)
    assert (data["available"], data["readiness"]) == (True, "verification_needed")
    assert (data["verification"]["state"], data["verification"]["status"]) == ("not_started", "invalid")
    assert await self.stored(world) == ("invalid", None)

  @readiness_stub
  async def test_answers_ready_for_a_company_whose_only_account_is_the_owners_private_one(self, world: World) -> None:
    """Its payments are tried without the verification."""
    world.bank(get_company_verification={"status": "invalid", "validUntil": None})
    await self.bank_account(world, "personal")
    data = await self.availability(world)
    assert (data["accounts"][0]["account_context"], data["readiness"], data["verification"]["state"]) == ("private", "ready", "not_started")

  @readiness_stub
  async def test_still_answers_the_availability_when_the_provider_cannot_be_asked_and_nothing_is_on_file(self, world: World) -> None:
    world.bank(get_company_verification=provider_error("down", "PROVIDER_DOWN", True))
    await self.bank_account(world)
    data = await self.availability(world)
    assert (data["available"], data["readiness"], data["verification"]) == (True, "verification_unknown", None)

  @readiness_stub
  @prepare_stub
  async def test_availability_answers_reason_subscription_for_a_company_without_the_paid_plan_and_prepare_refuses(self, world: World) -> None:
    world.bank()
    world.paid = False
    assert await self.availability(world) == {
      "available": False,
      "reason": "subscription",
      "provider": None,
      "accounts": [],
      "signer_known": False,
      "verification": None,
      "readiness": "unavailable",
    }
    prepared = await world.client.post("/payments/orders", json={"supplier_invoice_ids": [ORDER], "cash_account_id": BATCH})
    assert code(prepared) == (403, "PAYMENTS_UNAVAILABLE")
    assert prepared.json()["error"]["details"]["reason"] == "subscription"

  @verification_stub
  async def test_verification_answers_what_the_provider_says_about_the_company_stored_and_with_its_state(self, world: World) -> None:
    bank = world.bank(get_company_verification={"status": "valid", "validUntil": "2027-10-03"})
    res = await world.client.get("/payments/verification")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data.pop("checked_at")
    assert data == {"status": "valid", "valid_until": "2027-10-03", "state": "valid", "link_expires_at": None}
    [(party,)] = bank.asked("get_company_verification")
    assert (str(party["companyId"]), party["companyOrgNumber"]) == (str(world.company), "5566778899")
    assert await self.stored(world) == ("valid", "2027-10-03")

  @prepare_stub
  async def test_refuses_to_prepare_bank_payments_in_a_sandbox_company(self, world: World) -> None:
    world.bank()
    await world.session.execute(text("UPDATE company_settings SET is_sandbox = true WHERE company_id = :c"), {"c": world.company})
    res = await world.client.post("/payments/orders", json={"supplier_invoice_ids": [ORDER], "cash_account_id": BATCH})
    assert code(res) == (403, "PAYMENTS_UNAVAILABLE")
