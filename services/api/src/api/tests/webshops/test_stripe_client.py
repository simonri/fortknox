"""The platform's Stripe client (src/lib/stripe/client.ts getStripe) and this module's calls through the real SDK: only the HTTP
transport is a double, so a method, parameter or option the SDK does not take fails here and not at the first real company."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID, uuid4

import anyio
import pytest
import stripe
from api.billing import service as billing
from api.bookkeeping.rows import pg_row
from api.companies import capabilities
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.settings import settings
from api.stripe_payments import connect, payment_links, transaction_sync
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.webshops.conftest import row
from api.tests.webshops.stripe_fakes import ACCOUNT, connect_account
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

KEY = "sk_test_123"


class Transport(stripe.HTTPClient):
  """Stripe's API by path: the queued answers in order, each request recorded."""

  name = "test"

  def __init__(self) -> None:
    super().__init__()
    self.answers: dict[str, list[tuple[int, Any]]] = {}
    self.requests: list[tuple[str, str, dict[str, str], dict[str, str]]] = []

  def answer(self, path: str, body: Any, status: int = 200) -> None:
    self.answers.setdefault(path, []).append((status, body))

  def request(self, method: str, url: str, headers: Any, post_data: Any = None) -> tuple[str, int, dict[str, str]]:
    parts = urlsplit(url)
    self.requests.append((method, parts.netloc + parts.path, dict(parse_qsl(post_data or parts.query)), dict(headers)))
    status, body = self.answers[parts.path].pop(0)
    return json.dumps(body), status, {}

  def _sleep_time_seconds(self, *_args: Any, **_kwargs: Any) -> float:
    return 0

  def close(self) -> None:
    pass


@pytest.fixture(autouse=True)
def _fresh_client() -> Iterator[None]:
  billing.get_stripe.cache_clear()
  yield
  billing.get_stripe.cache_clear()


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> Transport:
  transport = Transport()
  monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", KEY)
  monkeypatch.setattr(settings, "STRIPE_CONNECT_CLIENT_ID", "ca_test_123")
  monkeypatch.setattr("stripe._stripe_client.new_default_http_client", lambda *_args, **_kwargs: transport)
  return transport


def page(*data: Any, has_more: bool = False) -> dict[str, Any]:
  return {"object": "list", "data": list(data), "has_more": has_more, "url": "/v1/x"}


class TestGetStripe:
  async def test_is_one_client_on_the_platform_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", KEY)
    client = billing.get_stripe()
    assert isinstance(client, stripe.StripeClient)
    assert billing.get_stripe() is client

  async def test_refuses_without_a_key_and_works_once_there_is_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "")
    with pytest.raises(RuntimeError, match="STRIPE_SECRET_KEY is not configured"):
      billing.get_stripe()
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", KEY)
    assert billing.get_stripe() is not None

  async def test_speaks_the_api_version_accounted_did(self) -> None:
    assert stripe.api_version == "2026-06-24.dahlia"


class TestConnectCalls:
  async def test_exchanges_the_code_and_deauthorizes(self, http: Transport) -> None:
    http.answer("/oauth/token", {"stripe_user_id": ACCOUNT, "livemode": False})
    http.answer("/oauth/deauthorize", {"stripe_user_id": ACCOUNT})
    assert await connect.exchange_code_for_account("ac_1") == connect.ConnectedAccount(ACCOUNT, False)
    await connect.deauthorize_account(ACCOUNT)
    [token, deauthorize] = http.requests
    assert token[:3] == ("post", "connect.stripe.com/oauth/token", {"grant_type": "authorization_code", "code": "ac_1"})
    assert deauthorize[2] == {"client_id": "ca_test_123", "stripe_user_id": ACCOUNT}
    assert token[3]["Authorization"] == f"Bearer {KEY}"

  async def test_reads_the_display_name(self, http: Transport) -> None:
    http.answer(f"/v1/accounts/{ACCOUNT}", {"id": ACCOUNT, "object": "account", "settings": {"dashboard": {"display_name": "Test Shop"}}})
    assert await connect.fetch_account_display_name(ACCOUNT) == "Test Shop"

  async def test_knows_a_severed_connection_from_a_passing_failure(self, http: Transport) -> None:
    refused = {"error": {"type": "invalid_request_error", "code": "account_invalid", "message": "The provided key does not have access"}}
    revoked = {"error": "invalid_client", "error_description": "This application is not connected to your platform"}
    http.answer("/v1/payouts", refused, 403)
    http.answer("/oauth/deauthorize", revoked, 401)
    http.answer("/v1/payouts", {"error": {"type": "api_error", "message": "Something went wrong"}}, 400)

    async def payouts() -> None:
      await transaction_sync.call_stripe(billing.get_stripe().v1.payouts.list, {"limit": 1}, account=ACCOUNT, deadline_ms=None)

    with pytest.raises(stripe.PermissionError) as permission:
      await payouts()
    with pytest.raises(stripe.StripeError) as severed:
      await connect.deauthorize_account(ACCOUNT)
    with pytest.raises(stripe.StripeError) as passing:
      await payouts()
    assert [connect.is_revoked_connection_error(e.value) for e in (permission, severed, passing)] == [True, True, False]


class TestPaymentLinkCalls:
  async def test_creates_and_deactivates_a_link_on_the_connected_account(
    self, http: Transport, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(capabilities, "has_capability", AsyncSpy(True))
    monkeypatch.setattr(onboarding_service, "is_sandbox_company", AsyncSpy(False))
    await connect_account(session, company, user.id)
    http.answer("/v1/prices", {"id": "price_1", "object": "price"})
    http.answer("/v1/payment_links", {"id": "plink_1", "object": "payment_link", "url": "https://buy.stripe.com/test_abc"})
    http.answer("/v1/payment_links/plink_1", {"id": "plink_1", "object": "payment_link", "active": False})
    invoice = {"id": str(uuid4()), "invoice_number": "1001", "document_type": "invoice", "status": "sent", "currency": "SEK"}
    invoice |= {"total": Decimal(1250), "remaining_amount": Decimal(1250), "ore_rounding": True, "payment_link_url": None}
    link = await payment_links.create_invoice_payment_link(session, str(company), str(user.id), invoice)
    assert link == {"url": "https://buy.stripe.com/test_abc", "externalId": "plink_1"}
    assert await payment_links.deactivate_payment_link(session, str(company), "plink_1") is True
    [price, created, updated] = http.requests
    assert (price[2]["unit_amount"], price[2]["product_data[name]"]) == ("125000", "Faktura 1001")
    assert (created[2]["line_items[0][price]"], created[2]["restrictions[completed_sessions][limit]"]) == ("price_1", "1")
    assert updated[2] == {"active": "false"}
    assert {r[3]["Stripe-Account"] for r in http.requests} == {ACCOUNT}
    assert price[3]["Idempotency-Key"] == f"acc_inv_price_{invoice['id']}_125000"
    assert created[3]["Idempotency-Key"] == f"acc_inv_plink_{invoice['id']}_125000"


class TestFeedCalls:
  async def test_a_run_lists_marks_and_stores_a_sale(self, http: Transport, session: AsyncSession, company: UUID, user: User) -> None:
    now = datetime.now(UTC)
    source = {"id": "ch_1", "object": "charge", "payment_intent": "pi_1", "billing_details": {"name": "Anna Andersson"}}
    sale = {"id": "txn_1", "object": "balance_transaction", "type": "charge", "amount": 50_000, "fee": 1_450, "currency": "sek", "source": source}
    sale |= {"created": int((now - timedelta(minutes=5)).timestamp()), "available_on": int(now.timestamp()) + 86_400, "fee_details": []}
    http.answer("/v1/payouts", page())
    # The open balance before the feed start, then the time since.
    http.answer("/v1/balance_transactions", page(sale))
    http.answer("/v1/balance_transactions", page())
    http.answer("/v1/checkout/sessions", page({"id": "cs_1", "object": "checkout.session", "managed_payments": {"enabled": True}}))
    http.answer("/v1/payment_intents/pi_1", {"id": "pi_1", "object": "payment_intent", "managed_payments": {"enabled": True}})
    connected_at = now - timedelta(hours=1)
    connection_id = await connect_account(session, company, user.id, connected_at=connected_at, last_balance_txn_synced_at=connected_at)
    connection = pg_row(await row(session, "stripe_connections", connection_id))
    deadline = now.timestamp() * 1000 + 240_000
    summary = await transaction_sync.sync_stripe_balance_transactions(session, connection, None, deadline)
    assert (summary.fetched, summary.imported, summary.errors) == (1, 2, 0)
    paths = {r[1].removeprefix("api.stripe.com") for r in http.requests}
    assert paths == {"/v1/balance_transactions", "/v1/checkout/sessions", "/v1/payment_intents/pi_1", "/v1/payouts"}
    assert {r[3]["Stripe-Account"] for r in http.requests} == {ACCOUNT}
    listings = [r for r in http.requests if r[1].endswith("balance_transactions")]
    assert [r[2]["expand[0]"] for r in listings] == ["data.source"] * 2

  async def test_retries_twice_without_a_deadline_and_once_under_one(self, http: Transport) -> None:
    for _ in range(5):
      http.answer("/v1/payouts", {"error": {"message": "down"}}, 500)
    method = billing.get_stripe().v1.payouts.list
    with pytest.raises(stripe.StripeError):
      await transaction_sync.call_stripe(method, {}, account=ACCOUNT, deadline_ms=None)
    assert len(http.requests) == 3
    with pytest.raises(stripe.StripeError), anyio.fail_after(10):
      await transaction_sync.call_stripe(method, {}, account=ACCOUNT, deadline_ms=1.0)
    assert len(http.requests) == 5
