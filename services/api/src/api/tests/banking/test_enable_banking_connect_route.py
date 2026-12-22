"""Port of src/extensions/general/enable-banking/__tests__/connect-cleanup.test.ts (19 cases, 21 rows; the zombie case's is()-filter
assertions are their own test, test_keeps_established_rows_out_of_the_sweep): POST
/extensions/ext/enable-banking/connect, the credential prefill, the never-activated row sweep, the auth-method pinning
and the existing-connection guard.

As in the TS, startAuthorization, the auth-method lookup, deleteSession and retireBankConnection (the disconnect
route's sequence, covered by test_enable_banking_disconnect_route) are replaced, and the capability gate is allowed.
The TS queued one Supabase answer per `from()` call and inspected the query chains; here the answers are real
bank_connections and companies rows, and "the sweep deleted / nothing was inserted / the guard filtered on the dead
statuses" is the rows the request leaves behind.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.cash_accounts.manage import CashAccountRpcError
from api.models.user import User
from api.open_banking import api_client, extension, retire_connection
from api.tests.banking.enable_banking_harness import Gates, body_of, make_ctx, make_request, route
from api.tests.banking.enable_banking_harness import gates as gates
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CONNECT = route("POST", "/connect")


class Harness:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.order: list[str] = []
    self.start_calls: list[tuple[Any, ...]] = []
    self.method_calls: list[tuple[Any, ...]] = []
    self.method: Any = None
    self.retire_calls: list[dict[str, Any]] = []
    self.retire_error: Exception | None = None
    self.delete_calls: list[str] = []
    self.reads: list[str] = []

    async def start_authorization(*args: Any) -> dict[str, Any]:
      self.order.append("start")
      self.start_calls.append(args)
      return {"url": "https://bank.example/auth", "authorization_id": "auth-1"}

    async def preferred(*args: Any) -> Any:
      self.method_calls.append(args)
      return self.method

    async def retire(session: AsyncSession, company_id: str, user_id: str, connection_id: str, log: Any, emit: Any = None) -> None:
      self.order.append("retire")
      self.retire_calls.append({"companyId": company_id, "userId": user_id, "connectionId": connection_id})
      if self.retire_error is not None:
        raise self.retire_error
      # The disconnect route's effect: the connection is revoked.
      await session.execute(text("UPDATE bank_connections SET status = 'revoked', session_id = NULL WHERE id = :id"), {"id": connection_id})

    async def delete_session(session_id: str) -> None:
      self.delete_calls.append(session_id)

    original_fetch_one = extension._fetch_one

    async def fetch_one(session: AsyncSession, sql: str, params: dict[str, Any]) -> Any:
      self.reads.append(sql)
      return await original_fetch_one(session, sql, params)

    monkeypatch.setattr(api_client, "start_authorization", start_authorization)
    monkeypatch.setattr(api_client, "get_preferred_auth_method_details", preferred)
    monkeypatch.setattr(api_client, "delete_session", delete_session)
    monkeypatch.setattr(retire_connection, "retire_bank_connection", retire)
    monkeypatch.setattr(extension, "_fetch_one", fetch_one)


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch, gates: Gates) -> Harness:
  return Harness(monkeypatch)


async def insert_connection(
  session: AsyncSession,
  company: UUID,
  user: User,
  *,
  status: str,
  bank_name: str = "Nordea",
  created_ago_ms: float = 60 * 60 * 1000,
  **columns: Any,
) -> str:
  connection_id = uuid4()
  values: dict[str, Any] = {
    "id": connection_id,
    "user_id": user.id,
    "company_id": company,
    "bank_name": bank_name,
    "status": status,
    "created_at": datetime.now(UTC) - timedelta(milliseconds=created_ago_ms),
    **columns,
  }
  if "accounts_data" in values and values["accounts_data"] is not None:
    values["accounts_data"] = json.dumps(values["accounts_data"])
  cols = ", ".join(values)
  binds = ", ".join(f"CAST(:{k} AS jsonb)" if k == "accounts_data" else f":{k}" for k in values)
  await session.execute(text(f"INSERT INTO bank_connections ({cols}) VALUES ({binds})"), values)
  return str(connection_id)


async def connections(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  rows = (await session.execute(text("SELECT * FROM bank_connections WHERE company_id = :c ORDER BY created_at"), {"c": company})).mappings().all()
  return [dict(r) for r in rows]


def connect_request(body: dict[str, Any] | None = None) -> Any:
  return make_request("POST", "/connect", body or {"aspsp_name": "Nordea", "aspsp_country": "SE", "psu_type": "business"})


def started_line(log: Any) -> dict[str, Any]:
  return next(fields for message, fields in log.calls["info"] if "Starting bank connection" in message)


class TestConnectCredentialPrefill:
  async def _company(self, session: AsyncSession, company: UUID, org_number: str | None, entity_type: str = "aktiebolag") -> None:
    await session.execute(text("UPDATE companies SET org_number = :o, entity_type = :e WHERE id = :c"), {"o": org_number, "e": entity_type, "c": company})

  async def test_prefills_company_id_from_the_org_number_when_the_pinned_method_asks_for_it(
    self, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # Handelsbanken business.
    h.method = {
      "name": "BANKID",
      "approach": "DECOUPLED",
      "hidden_method": True,
      "credentials": [
        {"name": "userId", "required": True, "template": "^(19|20)\\d{2}[01]\\d[0-3]\\d\\d{4}$"},
        {"name": "companyId", "required": True, "template": "^\\d{10}$"},
      ],
    }
    await self._company(session, company, "554455-6672")
    ctx, log, _ = make_ctx(session, company, user.id)
    response = await CONNECT(connect_request(), ctx)
    assert response.status_code == 200
    assert len(h.start_calls) == 1
    args = h.start_calls[0]
    assert args[5] == "BANKID"
    assert args[7] == {"companyId": "5544556672"}
    # The value never reaches the log line; only which keys were sent.
    started = started_line(log)
    assert started["credentials_prefilled"] == ["companyId"]
    assert "5544556672" not in json.dumps(started)

  async def test_sends_no_company_id_for_a_sole_trader(self, h: Harness, session: AsyncSession, company: UUID, user: User) -> None:
    # Nordea business: the person types it on the bank page.
    h.method = {"name": "BANKID", "approach": "DECOUPLED", "hidden_method": True, "credentials": [{"name": "companyId", "required": True}]}
    await self._company(session, company, "198501011234", "enskild_firma")
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await CONNECT(connect_request(), ctx)
    assert response.status_code == 200
    assert h.start_calls[0][7] is None

  async def test_sends_no_credentials_and_never_reads_the_company_when_the_method_declares_none(
    self, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    h.method = {"name": "BANKID", "approach": "DECOUPLED", "hidden_method": True}
    await self._company(session, company, "554455-6672")
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await CONNECT(connect_request(), ctx)
    assert response.status_code == 200
    assert h.start_calls[0][7] is None
    assert not any("FROM companies" in sql for sql in h.reads)


class TestConnectNeverActivatedRowCleanup:
  async def test_deletes_stale_pending_and_error_zombies_instead_of_parking_them_in_error(
    self, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # The latest pending row is stale (45 s > 30 s threshold): not a live attempt.
    stale = await insert_connection(session, company, user, status="pending", created_ago_ms=45_000)
    old_error = await insert_connection(session, company, user, status="error", created_ago_ms=90_000)
    ctx, _, _ = make_ctx(session, company, user.id)

    response = await CONNECT(connect_request(), ctx)

    assert response.status_code == 200
    body = body_of(response)
    assert body["authorization_url"] == "https://bank.example/auth"
    rows = await connections(session, company)
    ids = {str(r["id"]) for r in rows}
    # The never-activated rows are DELETEd; only the fresh connection remains.
    assert stale not in ids
    assert old_error not in ids
    assert [str(r["id"]) for r in rows] == [body["connection_id"]]
    # Nothing is parked as status 'error'.
    assert all(r["status"] != "error" for r in rows)

  async def test_keeps_established_rows_out_of_the_sweep(self, h: Harness, session: AsyncSession, company: UUID, user: User) -> None:
    # The sweep's session_id / accounts_data guards (the TS asserted the is() filters on the sweep chain).
    with_session = await insert_connection(session, company, user, status="error", session_id="live-session", created_ago_ms=90_000)
    with_accounts = await insert_connection(session, company, user, status="pending", accounts_data=[], created_ago_ms=90_000)
    ctx, _, _ = make_ctx(session, company, user.id)
    await CONNECT(connect_request({"aspsp_name": "Nordea", "aspsp_country": "SE", "psu_type": "business", "force_new": True}), ctx)
    ids = {str(r["id"]) for r in await connections(session, company)}
    assert {with_session, with_accounts} <= ids

  async def test_still_rejects_a_duplicate_connect_while_a_recent_pending_attempt_is_live(
    self, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # The latest pending row is 5 s old: the user is mid-redirect at the bank.
    live = await insert_connection(session, company, user, status="pending", created_ago_ms=5_000)
    ctx, _, _ = make_ctx(session, company, user.id)

    response = await CONNECT(connect_request(), ctx)

    assert response.status_code == 409
    assert body_of(response) == {"error": "En anslutning pågår redan. Vänta och försök igen."}
    # No sweep while an attempt is live: the live pending row survives.
    assert [str(r["id"]) for r in await connections(session, company)] == [live]
    assert h.start_calls == []

  async def test_sweeps_error_zombies_even_when_no_pending_row_exists(self, h: Harness, session: AsyncSession, company: UUID, user: User) -> None:
    old_error = await insert_connection(session, company, user, status="error")
    ctx, _, _ = make_ctx(session, company, user.id)

    response = await CONNECT(connect_request(), ctx)

    assert response.status_code == 200
    assert old_error not in {str(r["id"]) for r in await connections(session, company)}


class TestConnectAuthMethodPinning:
  def handelsbanken(self) -> Any:
    return connect_request({"aspsp_name": "Handelsbanken", "aspsp_country": "SE", "psu_type": "business"})

  async def test_forwards_the_pinned_method_name_into_the_auth_method_argument(self, h: Harness, session: AsyncSession, company: UUID, user: User) -> None:
    # Handelsbanken corporate regression: Mobile BankID is a hidden DECOUPLED method carrying NO psu_types.
    h.method = {"name": "BANKID", "approach": "DECOUPLED", "hidden_method": True, "title": "Bank ID"}
    ctx, log, _ = make_ctx(session, company, user.id)
    response = await CONNECT(self.handelsbanken(), ctx)
    assert response.status_code == 200
    assert h.method_calls == [("Handelsbanken", "SE", "business")]
    assert len(h.start_calls) == 1
    args = h.start_calls[0]
    assert (args[0], args[1], args[4], args[5]) == ("Handelsbanken", "SE", "business", "BANKID")
    # A pinned method without psu_types applies to all PSU types: '(all)', never '(aspsp default)'.
    started = started_line(log)
    assert started["auth_method"] == "BANKID"
    assert started["auth_method_psu_types"] == "(all)"

  async def test_passes_no_auth_method_when_no_method_is_pinned(self, h: Harness, session: AsyncSession, company: UUID, user: User) -> None:
    h.method = None
    ctx, log, _ = make_ctx(session, company, user.id)
    response = await CONNECT(self.handelsbanken(), ctx)
    assert response.status_code == 200
    assert len(h.start_calls) == 1
    assert h.start_calls[0][5] is None
    started = started_line(log)
    assert started["auth_method"] == "(aspsp default)"
    assert started["auth_method_psu_types"] == "(aspsp default)"

  async def test_forwards_the_pinned_method_on_reconnect_while_retaining_the_old_consent(
    self, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    h.method = {"name": "BANKID", "approach": "DECOUPLED", "hidden_method": True, "title": "Bank ID"}
    existing = await insert_connection(
      session,
      company,
      user,
      status="expired",
      bank_name="Handelsbanken",
      provider="handelsbanken-se",
      session_id="old-shared-consent",
      psu_type="business",
    )
    ctx, _, _ = make_ctx(session, company, user.id)

    response = await CONNECT(make_request("POST", "/connect", {"connection_id": existing}), ctx)

    assert response.status_code == 200
    assert body_of(response) == {"connection_id": existing, "authorization_url": "https://bank.example/auth"}
    assert len(h.start_calls) == 1
    args = h.start_calls[0]
    assert (args[0], args[1], args[4], args[5]) == ("Handelsbanken", "SE", "business", "BANKID")
    assert h.delete_calls == []
    # The old consent is held (session_id kept) and the row stays 'expired' with the new CSRF state.
    row = next(r for r in await connections(session, company) if str(r["id"]) == existing)
    assert row["session_id"] == "old-shared-consent"
    assert row["status"] == "expired"
    assert row["oauth_state"] == args[3]
    assert row["authorization_id"] == "auth-1"


class TestConnectExistingConnectionGuard:
  async def test_returns_409_existing_connection_when_a_dead_expired_row_for_the_same_bank_exists(
    self, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    existing = await insert_connection(session, company, user, status="expired")
    ctx, _, _ = make_ctx(session, company, user.id)

    response = await CONNECT(connect_request(), ctx)

    assert response.status_code == 409
    body = body_of(response)
    assert body["code"] == "EXISTING_CONNECTION"
    assert body["existing_connection_id"] == existing
    # The message names the bank and points at Förnya samtycke.
    assert "Nordea" in body["error"]
    assert "behöver förnyas" in body["error"]
    assert "Förnya samtycke" in body["error"]
    # The bank flow is never started and no duplicate row is inserted.
    assert h.start_calls == []
    assert len(await connections(session, company)) == 1

  async def test_answers_pending_selection_when_the_blocking_row_only_waits_for_account_selection(
    self, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    waiting = await insert_connection(
      session,
      company,
      user,
      status="pending_selection",
      consent_expires=datetime.now(UTC) + timedelta(days=30),
      accounts_data=[{"uid": "acc-1", "currency": "SEK", "iban": "SE1111", "enabled": True}],
    )
    ctx, _, _ = make_ctx(session, company, user.id)

    response = await CONNECT(connect_request(), ctx)

    # Still a 409 so a stale client never navigates to an undefined authorization_url.
    assert response.status_code == 409
    body = body_of(response)
    assert body["code"] == "PENDING_SELECTION"
    assert body["existing_connection_id"] == waiting
    assert "Nordea" in body["error"]
    assert "Välj" in body["error"]
    assert "Förnya samtycke" not in body["error"]
    assert h.start_calls == []
    assert len(await connections(session, company)) == 1
    assert h.retire_calls == []

  CLAIMED_ONLY = [{"uid": "acc-1", "currency": "SEK", "iban": "SE2222", "enabled": False, "claimed_by_company_id": "company-2"}]

  @pytest.mark.parametrize(
    ("accounts", "consent_days"),
    [(CLAIMED_ONLY, 30), ([], 30), (CLAIMED_ONLY, -1)],
    ids=["every account is booked by another company", "the consent carries no accounts", "its consent has lapsed as well"],
  )
  async def test_removes_a_waiting_connection_with_nothing_to_pick_and_starts_a_new_login(
    self, accounts: list[Any], consent_days: int, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    nothing = await insert_connection(
      session, company, user, status="pending_selection", consent_expires=datetime.now(UTC) + timedelta(days=consent_days), accounts_data=accounts
    )
    ctx, _, _ = make_ctx(session, company, user.id)

    response = await CONNECT(connect_request(), ctx)

    assert response.status_code == 200
    body = body_of(response)
    assert body["authorization_url"] == "https://bank.example/auth"
    assert h.retire_calls == [{"companyId": str(company), "userId": str(user.id), "connectionId": nothing}]
    # Removed before the bank is asked for a new login.
    assert h.order.index("retire") < h.order.index("start")
    fresh = next(r for r in await connections(session, company) if str(r["id"]) == body["connection_id"])
    assert fresh["status"] == "pending"

  async def test_starts_no_new_login_when_the_connection_with_nothing_to_pick_cannot_be_removed(
    self, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    h.retire_error = CashAccountRpcError("BANK_CONFIGURATION_CHANGED", "PT409")
    await insert_connection(session, company, user, status="pending_selection", consent_expires=datetime.now(UTC) + timedelta(days=30), accounts_data=[])
    ctx, _, _ = make_ctx(session, company, user.id)

    response = await CONNECT(connect_request(), ctx)

    # The refusal is answered like the disconnect route answers it, not as a generic 500.
    assert response.status_code == 409
    assert h.start_calls == []
    assert len(await connections(session, company)) == 1

  async def test_falls_back_to_existing_connection_when_the_waiting_row_has_outlived_its_consent(
    self, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    waiting = await insert_connection(
      session,
      company,
      user,
      status="pending_selection",
      consent_expires=datetime.now(UTC) - timedelta(days=1),
      accounts_data=[{"uid": "acc-1", "currency": "SEK", "iban": "SE1111", "enabled": True}],
    )
    ctx, _, _ = make_ctx(session, company, user.id)

    response = await CONNECT(connect_request(), ctx)

    assert response.status_code == 409
    body = body_of(response)
    # Nothing to resume: selecting accounts on a dead consent cannot sync.
    assert body["code"] == "EXISTING_CONNECTION"
    assert body["existing_connection_id"] == waiting
    assert h.start_calls == []

  async def test_never_409s_over_an_active_same_bank_connection(self, h: Harness, session: AsyncSession, company: UUID, user: User) -> None:
    # Only an ACTIVE row exists for this bank: the guard's dead-status filter (expired, error, pending_selection) never
    # returns it, so the second legitimate login goes through.
    active = await insert_connection(session, company, user, status="active", session_id="first-login", accounts_data=[])
    ctx, _, _ = make_ctx(session, company, user.id)

    response = await CONNECT(connect_request(), ctx)

    assert response.status_code == 200
    body = body_of(response)
    assert body["connection_id"] != active
    assert len(h.start_calls) == 1
    assert {str(r["id"]) for r in await connections(session, company)} == {active, body["connection_id"]}

  async def test_force_new_bypasses_the_guard_and_inserts_a_fresh_row(self, h: Harness, session: AsyncSession, company: UUID, user: User) -> None:
    dead = await insert_connection(session, company, user, status="expired")
    ctx, _, _ = make_ctx(session, company, user.id)

    response = await CONNECT(
      connect_request({"aspsp_name": "Nordea", "aspsp_country": "SE", "psu_type": "business", "force_new": True}),
      ctx,
    )

    assert response.status_code == 200
    body = body_of(response)
    assert len(h.start_calls) == 1
    assert {str(r["id"]) for r in await connections(session, company)} == {dead, body["connection_id"]}


class TestConnectWhenOpenPaymentsAlreadyReadsTheBank:
  """The lookup itself is api.open_banking.open_payments_sibling's; here the Open Payments row is a real one and the
  recorded call is the one the route makes."""

  @pytest.fixture(autouse=True)
  def _record(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.sibling_calls: list[tuple[str, str]] = []
    original = extension.find_open_payments_sibling

    async def find(session: AsyncSession, company_id: str, bank_name: str) -> Any:
      self.sibling_calls.append((str(company_id), bank_name))
      return await original(session, company_id, bank_name)

    monkeypatch.setattr(extension, "find_open_payments_sibling", find)

  async def _open_payments(self, session: AsyncSession, company: UUID, user: User) -> str:
    return await insert_connection(
      session,
      company,
      user,
      status="active",
      bank_name="Länsförsäkringar",
      aggregator="open_payments",
      provider="open_payments",
      bic="SWEDSESS",
      session_id="consent-1",
    )

  async def test_refuses_before_the_bank_login_and_names_the_connection_that_holds_the_bank(
    self, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    held = await self._open_payments(session, company, user)
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await CONNECT(connect_request({"aspsp_name": "Länsförsäkringar Bank", "aspsp_country": "SE", "psu_type": "business"}), ctx)
    assert response.status_code == 409
    body = body_of(response)
    assert body["code"] == "OPEN_PAYMENTS_CONNECTION_EXISTS"
    assert body["existing_connection_id"] == held
    assert "Länsförsäkringar" in body["error"]
    assert "Koppla bort" in body["error"]
    assert self.sibling_calls == [(str(company), "Länsförsäkringar Bank")]
    assert h.start_calls == []
    # Nothing was written: no pending row for an attempt that never starts.
    assert [str(r["id"]) for r in await connections(session, company)] == [held]

  async def test_force_new_does_not_pass_it(self, h: Harness, session: AsyncSession, company: UUID, user: User) -> None:
    # The callback would refuse the accounts all the same.
    await self._open_payments(session, company, user)
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await CONNECT(connect_request({"aspsp_name": "Länsförsäkringar Bank", "aspsp_country": "SE", "force_new": True}), ctx)
    assert response.status_code == 409
    assert h.start_calls == []

  async def test_a_reconnect_of_an_enable_banking_row_is_not_asked(self, h: Harness, session: AsyncSession, company: UUID, user: User) -> None:
    # That row already holds its own accounts.
    await self._open_payments(session, company, user)
    row = await insert_connection(session, company, user, status="expired", bank_name="Länsförsäkringar Bank", provider="lansforsakringar-bank-se")
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await CONNECT(connect_request({"connection_id": row}), ctx)
    assert self.sibling_calls == []
    assert response.status_code == 200
