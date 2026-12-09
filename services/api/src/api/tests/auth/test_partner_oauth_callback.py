"""Tests of api.auth.partner_oauth_callback (src/lib/auth/partner-oauth-callback.ts, which has no TS test of its own;
Accounted covered it through the Stripe and Zettle callback routes, webshops.api.01).

The flow runs against real stripe_connections and oauth_used_codes rows; the partner's exchange is a recorder and the
signed-in user is the reader the caller passes, as the route will wire it.
"""

from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
from api.auth import partner_oauth_callback
from api.auth.oauth_codes import hash_auth_code
from api.auth.oauth_flow_binding import FLOW_INITIATOR_MISMATCH_MESSAGE
from api.auth.partner_oauth_callback import ACTIVATION_FAILED_MESSAGE, PartnerOAuthCallback, complete_partner_oauth_callback
from api.events.types import CoreEvent, StripeConnected, event
from api.settings import settings
from api.tests.auth.fake_requests import make_request
from api.tests.auth.tenancy_doubles import Tenancy
from api.tests.fixtures.pg import scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

APP = "https://app.example.se"
RETURN_URL = f"{APP}/import?mode=stripe"
CONFLICT = "Stripe-kontot är redan anslutet till ett företag."


class Registry:
  def __init__(self, enabled: bool) -> None:
    self.enabled = enabled

  def get(self, extension_id: str) -> object | None:
    return object() if self.enabled and extension_id == "stripe" else None


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch, tenancy: Tenancy) -> Tenancy:
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", APP)
  monkeypatch.setattr(partner_oauth_callback, "extension_registry", Registry(True))
  tenancy.canonical = APP
  return tenancy


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[CoreEvent]:
  events: list[CoreEvent] = []

  async def emit(ev: CoreEvent, *, session: AsyncSession | None) -> None:
    assert session is not None
    events.append(ev)

  monkeypatch.setattr(partner_oauth_callback.event_bus, "emit", emit)
  return events


class Exchange:
  def __init__(self, fields: dict[str, Any] | None = None, error: Exception | None = None, before: Any = None) -> None:
    self.calls: list[str] = []
    self.fields = fields if fields is not None else {"stripe_account_id": "acct_1", "livemode": False, "display_name": "Butiken AB"}
    self.error = error
    self.before = before

  async def __call__(self, code: str, pending: Mapping[str, Any]) -> dict[str, Any]:
    self.calls.append(code)
    if self.before is not None:
      await self.before(pending)
    if self.error is not None:
      raise self.error
    return dict(self.fields)


def stripe_flow(exchange: Exchange) -> PartnerOAuthCallback:
  async def return_url(_row: Mapping[str, Any] | None) -> str:
    return RETURN_URL

  return PartnerOAuthCallback(
    extension_id="stripe",
    display_name="Stripe",
    provider="stripe",
    table="stripe_connections",
    pending_columns="id, user_id, company_id, return_origin",
    return_url=return_url,
    exchange=exchange,
    activated_columns="id, company_id, user_id, stripe_account_id, livemode",
    conflict_message=CONFLICT,
    clear_on_failure={"display_name": None},
    connected_event=lambda row: event(
      StripeConnected(
        connection_id=str(row["id"]),
        stripe_account_id=row["stripe_account_id"],
        livemode=row["livemode"],
        user_id=str(row["user_id"]),
        company_id=str(row["company_id"]),
      )
    ),
  )


def signed_in(user_id: UUID | None):
  async def read() -> str | None:
    return str(user_id) if user_id else None

  return read


async def pending_row(session: AsyncSession, company_id: UUID, user_id: UUID) -> tuple[UUID, str]:
  state = str(uuid4())
  row_id = await scalar(
    session,
    "INSERT INTO stripe_connections (company_id, user_id, status, oauth_state, display_name) VALUES (:c, :u, 'pending', :s, 'gammal') RETURNING id",
    c=company_id,
    u=user_id,
    s=state,
  )
  return row_id, state


async def row(session: AsyncSession, row_id: UUID) -> dict[str, Any]:
  found = (await session.execute(text("SELECT * FROM stripe_connections WHERE id = :id"), {"id": row_id})).mappings().one()
  return dict(found)


def query_of(response: Any) -> dict[str, list[str]]:
  location = response.headers["location"]
  assert location.startswith(RETURN_URL + "&")
  query = parse_qs(urlsplit(location).query)
  assert query.pop("mode") == ["stripe"]
  return query


async def run(session: AsyncSession, query: str, exchange: Exchange, user_id: UUID | None) -> Any:
  request = make_request(f"{APP}/extensions/stripe/callback?{query}")
  return await complete_partner_oauth_callback(request, session, stripe_flow(exchange), read_session_user_id=signed_in(user_id))


@pytest.mark.asyncio
class TestPartnerOAuthCallback:
  async def test_answers_503_while_the_extension_is_disabled(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(partner_oauth_callback, "extension_registry", Registry(False))
    response = await run(session, "code=c&state=s", Exchange(), None)
    assert response.status_code == 503
    assert response.body == b'{"error":"Stripe extension is not enabled","code":"EXTENSION_DISABLED"}'

  async def test_a_denial_marks_the_pending_row_and_returns_with_the_partners_description(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    row_id, state = await pending_row(session, seeded.company_id, seeded.user_id)
    response = await run(session, f"error=access_denied&error_description=Avbr%C3%B6t+%26+gick&state={state}", Exchange(), seeded.user_id)
    assert response.status_code == 307
    assert response.headers["location"] == f"{RETURN_URL}&stripe_error=Avbr%C3%B6t%20%26%20gick"
    after = await row(session, row_id)
    assert (after["status"], after["error_message"], after["oauth_state"]) == ("error", "Avbröt & gick", None)

  async def test_a_denial_with_an_unreadable_state_still_returns(self, session: AsyncSession) -> None:
    response = await run(session, "error=server_error&state=not-a-uuid", Exchange(), None)
    assert query_of(response) == {"stripe_error": ["server_error"]}

  async def test_a_missing_code_or_state_ends_the_flow(self, session: AsyncSession) -> None:
    assert query_of(await run(session, "state=x", Exchange(), None)) == {"stripe_error": ["missing_parameters"]}
    assert query_of(await run(session, "code=x", Exchange(), None)) == {"stripe_error": ["missing_parameters"]}

  async def test_an_unknown_state_is_invalid(self, session: AsyncSession) -> None:
    exchange = Exchange()
    assert query_of(await run(session, f"code=c&state={uuid4()}", exchange, None)) == {"stripe_error": ["invalid_state"]}
    assert query_of(await run(session, "code=c&state=not-a-uuid", exchange, None)) == {"stripe_error": ["invalid_state"]}
    assert exchange.calls == []

  async def test_activates_the_row_burns_the_code_and_emits_the_connected_event(self, session: AsyncSession, emitted: list[CoreEvent]) -> None:
    seeded = await seed_company(session)
    row_id, state = await pending_row(session, seeded.company_id, seeded.user_id)
    exchange = Exchange()
    response = await run(session, f"code=ac_123&state={state}", exchange, seeded.user_id)
    assert query_of(response) == {"stripe_connected": ["true"]}
    assert exchange.calls == ["ac_123"]
    after = await row(session, row_id)
    assert (after["status"], after["stripe_account_id"], after["display_name"], after["oauth_state"], after["error_message"]) == (
      "active",
      "acct_1",
      "Butiken AB",
      None,
      None,
    )
    assert await scalar(session, "SELECT count(*) FROM oauth_used_codes WHERE code_hash = :h", h=hash_auth_code("ac_123")) == 1
    assert [(e.type, e.payload.connection_id, e.payload.company_id) for e in emitted] == [("stripe.connected", str(row_id), str(seeded.company_id))]  # type: ignore[attr-defined]

  async def test_sends_a_signed_out_browser_to_sign_in_and_leaves_the_row_and_the_code_untouched(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    row_id, state = await pending_row(session, seeded.company_id, seeded.user_id)
    exchange = Exchange()
    response = await run(session, f"code=ac_9&state={state}", exchange, None)
    assert response.status_code == 307
    assert response.headers["location"].startswith(f"{APP}/login?next=")
    assert exchange.calls == []
    assert (await row(session, row_id))["status"] == "pending"
    assert await scalar(session, "SELECT count(*) FROM oauth_used_codes WHERE code_hash = :h", h=hash_auth_code("ac_9")) == 0

  async def test_refuses_another_user_without_exchanging_and_leaves_the_row_pending(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    row_id, state = await pending_row(session, seeded.company_id, seeded.user_id)
    exchange = Exchange()
    response = await run(session, f"code=ac_9&state={state}", exchange, uuid4())
    assert query_of(response) == {"stripe_error": [FLOW_INITIATOR_MISMATCH_MESSAGE]}
    assert exchange.calls == []
    assert (await row(session, row_id))["status"] == "pending"

  async def test_a_replayed_code_is_refused_before_the_exchange(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    row_id, state = await pending_row(session, seeded.company_id, seeded.user_id)
    await session.execute(text("INSERT INTO oauth_used_codes (code_hash) VALUES (:h)"), {"h": hash_auth_code("ac_1")})
    exchange = Exchange()
    assert query_of(await run(session, f"code=ac_1&state={state}", exchange, seeded.user_id)) == {"stripe_error": ["invalid_state"]}
    assert exchange.calls == []
    assert (await row(session, row_id))["status"] == "pending"

  async def test_a_row_superseded_during_the_exchange_is_never_revived(self, session: AsyncSession, emitted: list[CoreEvent]) -> None:
    seeded = await seed_company(session)
    row_id, state = await pending_row(session, seeded.company_id, seeded.user_id)

    async def supersede(_pending: Mapping[str, Any]) -> None:
      await session.execute(text("UPDATE stripe_connections SET oauth_state = :s WHERE id = :id"), {"s": str(uuid4()), "id": row_id})

    response = await run(session, f"code=ac_2&state={state}", Exchange(before=supersede), seeded.user_id)
    assert query_of(response) == {"stripe_error": ["invalid_state"]}
    assert (await row(session, row_id))["status"] == "pending"
    assert emitted == []

  async def test_an_account_already_connected_elsewhere_is_a_conflict(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    other = await seed_company(session)
    await session.execute(
      text("INSERT INTO stripe_connections (company_id, user_id, status, stripe_account_id, livemode) VALUES (:c, :u, 'active', 'acct_1', false)"),
      {"c": other.company_id, "u": other.user_id},
    )
    row_id, state = await pending_row(session, seeded.company_id, seeded.user_id)
    response = await run(session, f"code=ac_3&state={state}", Exchange(), seeded.user_id)
    assert query_of(response) == {"stripe_error": ["account_already_connected"]}
    after = await row(session, row_id)
    assert (after["status"], after["error_message"], after["oauth_state"], after["display_name"]) == ("error", CONFLICT, None, None)

  async def test_a_failed_exchange_marks_the_row_failed(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    row_id, state = await pending_row(session, seeded.company_id, seeded.user_id)
    response = await run(session, f"code=ac_4&state={state}", Exchange(error=RuntimeError("stripe said no")), seeded.user_id)
    assert query_of(response) == {"stripe_error": ["connection_failed"]}
    after = await row(session, row_id)
    assert (after["status"], after["error_message"], after["oauth_state"]) == ("error", ACTIVATION_FAILED_MESSAGE, None)

  async def test_a_failed_event_emit_does_not_fail_the_connection(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async def emit(_ev: CoreEvent, *, session: AsyncSession | None) -> None:
      raise RuntimeError("bus down")

    monkeypatch.setattr(partner_oauth_callback.event_bus, "emit", emit)
    seeded = await seed_company(session)
    row_id, state = await pending_row(session, seeded.company_id, seeded.user_id)
    assert query_of(await run(session, f"code=ac_5&state={state}", Exchange(), seeded.user_id)) == {"stripe_connected": ["true"]}
    assert (await row(session, row_id))["status"] == "active"
