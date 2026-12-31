"""Ports of src/extensions/general/stripe/__tests__/payment-links.test.ts (18) and payment-link-event-contexts.test.ts (6).

The connection, the company settings and the credited invoice are real rows; Stripe's client, the capability and the sandbox check
are the doubles."""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, nullcontext
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.companies import capabilities
from api.events.bus import EventBus
from api.events.types import CreditNoteCreated, InvoicePaid, event
from api.integrations import registry as registry_module
from api.integrations.context_factory import create_extension_context
from api.integrations.registry import extension_registry
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.settings import settings
from api.stripe_payments import payment_links
from api.stripe_payments.extension import stripe_extension
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.fixtures.pg import as_user
from api.tests.invoicing.conftest import insert_invoice, upsert_settings
from api.tests.tenancy.conftest import make_company
from api.tests.webshops.stripe_fakes import CONNECTED, StripeFake, connect_account, install_stripe
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


def invoice(**overrides: Any) -> dict[str, Any]:
  """An eligible invoice with its own öresavrundning choice: no company read unless a test drops it."""
  return {
    "id": "inv-1",
    "invoice_number": "F-2026-0001",
    "document_type": "invoice",
    "status": "sent",
    "currency": "SEK",
    "total": Decimal(1250),
    "remaining_amount": Decimal(1250),
    "ore_rounding": True,
    "payment_link_url": None,
    **overrides,
  }


def failing_on(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, fragment: str) -> None:
  """The first statement naming `fragment` and every later one is refused by the database (division by zero)."""
  execute = session.execute

  async def refusing(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if fragment in str(statement):
      return await execute(text("SELECT 1 / 0"))
    return await execute(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", refusing)


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.stripe: StripeFake = install_stripe(monkeypatch)
    self.capability = AsyncSpy(True)
    self.sandbox = AsyncSpy(False)
    monkeypatch.setattr(capabilities, "has_capability", self.capability)
    monkeypatch.setattr(onboarding_service, "is_sandbox_company", self.sandbox)

  async def connect(self, **columns: Any) -> UUID:
    return await connect_account(self.session, self.company, self.user.id, **columns)

  async def create(self, **overrides: Any) -> dict[str, str] | None:
    return await payment_links.create_invoice_payment_link(self.session, str(self.company), str(self.user.id), invoice(**overrides))

  @property
  def charged(self) -> list[int]:
    return [params["unit_amount"] for params, _ in self.stripe.calls["prices.create"]]

  @property
  def ctx(self) -> Any:
    return create_extension_context(self.session, str(self.user.id), str(self.company), "stripe")

  def paid(self, **fields: Any) -> InvoicePaid:
    return InvoicePaid(
      invoice={"id": "inv-1", **fields}, payment_amount=Decimal(1250), payment_date="2026-10-26", user_id=str(self.user.id), company_id=str(self.company)
    )

  def credited(self, original: Any) -> CreditNoteCreated:
    return CreditNoteCreated(credit_note={"id": "cn-1", "credited_invoice_id": original}, user_id=str(self.user.id), company_id=str(self.company))

  async def original(self, **columns: Any) -> UUID:
    values = {"stripe_payment_link_id": "plink_9", "status": "sent", "invoice_number": "F-2026-0009", **columns}
    return await insert_invoice(self.session, self.company, self.user.id, **values)


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  return World(session, company, user, monkeypatch)


class TestCreateInvoicePaymentLink:
  @pytest.fixture(autouse=True)
  def nothing_priced_unless_eligible(self, world: World) -> Iterator[None]:
    yield
    assert len(world.stripe.calls["links.create"]) <= len(world.stripe.calls["prices.create"])

  async def test_none_when_connect_is_not_configured(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.connect()
    monkeypatch.setattr(settings, "STRIPE_CONNECT_CLIENT_ID", "")
    assert await world.create() is None
    assert world.charged == []

  async def test_none_for_sandbox_companies_without_an_external_call(self, world: World) -> None:
    await world.connect()
    world.sandbox.answer = True
    assert await world.create() is None
    assert world.charged == []

  async def test_none_without_the_stripe_payments_capability(self, world: World) -> None:
    await world.connect()
    world.capability.answer = False
    assert await world.create() is None
    assert world.charged == []
    assert world.capability.last == (world.session, str(world.company), "stripe_payments")

  async def test_none_without_an_active_connection(self, world: World) -> None:
    await world.connect(status="revoked")
    # Another company's active account is not this one's.
    other = await make_company(world.session, world.user, name="Annan AB")
    await connect_account(world.session, other, world.user.id, stripe_account_id="acct_other")
    assert await world.create() is None
    assert world.charged == []

  async def test_none_on_live_test_mode_drift_between_key_and_connection(self, world: World) -> None:
    await world.connect(livemode=True)
    with capture_logs() as logs:
      assert await world.create() is None
    assert world.charged == []
    [drift] = [entry for entry in logs if entry["event"].startswith("live/test mode drift")]
    assert (drift["log_level"], drift["companyId"], drift["connectionLivemode"]) == ("warning", str(world.company), True)

  async def test_none_when_nothing_is_payable(self, world: World) -> None:
    await world.connect()
    assert await world.create(status="paid", remaining_amount=Decimal(0)) is None
    assert world.charged == []

  async def test_a_single_use_link_for_the_payable_amount_in_ore_on_the_connected_account(self, world: World) -> None:
    await world.connect()
    # ROT/RUT: the customer pays the total less the deduction.
    result = await world.create(total=Decimal(2000), deduction_total=Decimal("765.44"), remaining_amount=Decimal("1234.56"))
    assert result == {"url": "https://buy.stripe.com/test_abc", "externalId": "plink_1"}
    assert world.stripe.calls["prices.create"] == [
      (
        {"currency": "sek", "unit_amount": 123456, "product_data": {"name": "Faktura F-2026-0001"}},
        {**CONNECTED, "idempotency_key": "acc_inv_price_inv-1_123456"},
      )
    ]
    assert world.stripe.calls["links.create"] == [
      (
        {
          "line_items": [{"price": "price_1", "quantity": 1}],
          "restrictions": {"completed_sessions": {"limit": 1}},
          "metadata": {"invoice_id": "inv-1", "company_id": str(world.company), "invoice_number": "F-2026-0001"},
        },
        {**CONNECTED, "idempotency_key": "acc_inv_plink_inv-1_123456"},
      )
    ]

  async def test_an_invoice_without_a_number_is_named_faktura(self, world: World) -> None:
    await world.connect()
    await world.create(invoice_number=None)
    assert world.stripe.calls["prices.create"][0][0]["product_data"] == {"name": "Faktura"}
    assert world.stripe.calls["links.create"][0][0]["metadata"]["invoice_number"] == ""

  async def test_fresh_idempotency_keys_when_the_payable_amount_changes(self, world: World) -> None:
    await world.connect()
    await world.create()
    # Draft amount changed before a resend: reusing the old key with new parameters would be rejected by Stripe.
    await world.create(total=Decimal("999.5"), ore_rounding=False)
    keys = [[options["idempotency_key"] for _, options in world.stripe.calls[name]] for name in ("prices.create", "links.create")]
    assert keys == [["acc_inv_price_inv-1_125000", "acc_inv_price_inv-1_99950"], ["acc_inv_plink_inv-1_125000", "acc_inv_plink_inv-1_99950"]]

  async def test_charges_what_the_invoice_asks_for_after_oresavrundning_not_the_exact_total(self, world: World) -> None:
    await world.connect()
    await world.create(total=Decimal("4312.5"), remaining_amount=Decimal("4312.5"))
    assert world.charged == [431300]

  async def test_prices_a_draft_without_a_choice_of_its_own_with_the_company_setting(self, world: World) -> None:
    await world.connect()
    await upsert_settings(world.session, world.company, world.user.id, ore_rounding=False)
    await world.create(status="draft", total=Decimal("4312.5"), ore_rounding=None)
    await upsert_settings(world.session, world.company, world.user.id, ore_rounding=True)
    await world.create(status="draft", total=Decimal("4312.5"), ore_rounding=None)
    assert world.charged == [431250, 431300]

  async def test_no_link_when_the_company_setting_cannot_be_read(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    connection = await world.connect()
    failing_on(monkeypatch, world.session, "ore_rounding")
    with pytest.raises(Exception, match="division by zero"):
      await world.create(ore_rounding=None)
    assert world.charged == []
    # The send that asked for the link goes on in the same transaction.
    assert (await world.session.execute(text("SELECT id FROM stripe_connections"))).scalar_one() == connection

  async def test_charges_the_remainder_of_a_partly_paid_invoice(self, world: World) -> None:
    await world.connect()
    await world.create(status="partially_paid", total=Decimal("4312.5"), paid_amount=Decimal(1000), remaining_amount=Decimal("3312.5"))
    assert world.charged == [331250]

  async def test_stripe_api_failures_reach_the_caller(self, world: World) -> None:
    await world.connect()
    world.stripe.answers["prices.create"] = Exception("rate limited")
    with pytest.raises(Exception, match="rate limited"):
      await world.create()


class TestDeactivation:
  async def test_deactivates_via_the_connected_account(self, world: World) -> None:
    await world.connect()
    assert await payment_links.deactivate_payment_link(world.session, str(world.company), "plink_1") is True
    assert world.stripe.calls["links.update"] == [("plink_1", {"active": False}, CONNECTED)]

  async def test_leaves_the_link_without_an_active_connection_or_a_configured_platform(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    assert await payment_links.deactivate_payment_link(world.session, str(world.company), "plink_1") is False
    await world.connect()
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "")
    assert await payment_links.deactivate_payment_link(world.session, str(world.company), "plink_1") is False
    assert world.stripe.calls["links.update"] == []

  async def test_invoice_paid_is_a_no_op_without_a_stripe_link_id(self, world: World) -> None:
    await world.connect()
    await payment_links.handle_invoice_paid(world.paid(stripe_payment_link_id=None), world.ctx)
    assert world.stripe.calls["links.update"] == []

  async def test_invoice_paid_swallows_failures_and_logs_them_as_errors(self, world: World) -> None:
    await world.connect()
    world.stripe.answers["links.update"] = Exception("gone")
    with capture_logs() as logs:
      await payment_links.handle_invoice_paid(world.paid(stripe_payment_link_id="plink_1"), world.ctx)
    assert len(world.stripe.calls["links.update"]) == 1
    # Nothing retries it and the link keeps taking money: an error, not a warning.
    [failed] = [entry for entry in logs if entry["event"] == "failed to deactivate payment link after invoice paid"]
    assert (failed["log_level"], failed["companyId"], failed["invoiceId"]) == ("error", str(world.company), "inv-1")
    assert (failed["paymentLinkId"], failed["reason"]) == ("plink_1", "gone")

  async def test_credit_note_created_reports_a_failed_read_instead_of_reading_it_as_no_link(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.connect()
    original = await world.original()
    failing_on(monkeypatch, world.session, "FROM invoices")
    with capture_logs() as logs:
      await payment_links.handle_credit_note_created(world.credited(str(original)), world.ctx)
    assert world.stripe.calls["links.update"] == []
    [failed] = [entry for entry in logs if entry["event"] == "failed to deactivate payment link after credit note"]
    assert (failed["log_level"], failed["invoiceId"], failed["reason"]) == ("error", str(original), "credited invoice read failed: division by zero")

  async def test_credit_note_created_deactivates_the_original_invoice_link(self, world: World) -> None:
    await world.connect()
    await payment_links.handle_credit_note_created(world.credited(str(await world.original())), world.ctx)
    assert world.stripe.calls["links.update"] == [("plink_9", {"active": False}, CONNECTED)]

  async def test_credit_note_created_never_reads_another_companys_invoice(self, world: World) -> None:
    await world.connect()
    other = await make_company(world.session, world.user, name="Annan AB")
    foreign = await insert_invoice(world.session, other, world.user.id, stripe_payment_link_id="plink_foreign")
    await payment_links.handle_credit_note_created(world.credited(str(foreign)), world.ctx)
    await payment_links.handle_credit_note_created(world.credited(None), world.ctx)
    assert world.stripe.calls["links.update"] == []


@pytest.mark.parametrize("emitter", ["request", "worker", "without_session"])
class TestHandlersInEveryEmitPath:
  """The handlers through the real registry, bus and context factory, once per path that emits. Accounted's paths differed in the
  cookie client the context could end up on (B15); here they differ in the session: a request's, a worker's (no user context), or
  none, where the handler opens its own."""

  @pytest.fixture
  def bus(self, world: World, emitter: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[EventBus]:
    @asynccontextmanager
    async def own_session() -> AsyncIterator[AsyncSession]:
      yield world.session

    def unexpected() -> Any:
      raise AssertionError("the handler has the emitter's session")

    monkeypatch.setattr(payment_links, "AsyncSessionMaker", own_session if emitter == "without_session" else unexpected)
    bus = EventBus()
    monkeypatch.setattr(registry_module, "_context_factory", create_extension_context)
    saved = extension_registry.get_all()
    for extension in saved:
      extension_registry.unregister(extension.id)
    with pytest.MonkeyPatch.context() as patch:
      patch.setattr(registry_module, "event_bus", bus)
      extension_registry.register(stripe_extension)
      yield bus
      extension_registry.clear()
    # Back on the process's own bus, or every later test in this worker misses these subscriptions.
    for extension in saved:
      extension_registry.register(extension)

  async def emit(self, world: World, bus: EventBus, emitter: str, payload: Any) -> None:
    session = None if emitter == "without_session" else world.session
    async with as_user(world.session, world.user.id, world.company) if emitter == "request" else nullcontext():
      await bus.emit(event(payload), session=session)

  async def test_credit_note_created_deactivates_the_credited_invoice_link(self, world: World, bus: EventBus, emitter: str) -> None:
    await world.connect()
    await self.emit(world, bus, emitter, world.credited(str(await world.original())))
    assert world.stripe.calls["links.update"] == [("plink_9", {"active": False}, CONNECTED)]

  async def test_invoice_paid_deactivates_the_paid_invoice_link(self, world: World, bus: EventBus, emitter: str) -> None:
    await world.connect()
    await self.emit(world, bus, emitter, world.paid(stripe_payment_link_id="plink_9"))
    assert world.stripe.calls["links.update"] == [("plink_9", {"active": False}, CONNECTED)]
