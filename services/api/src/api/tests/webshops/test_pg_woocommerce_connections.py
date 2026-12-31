"""Port of tests/pg/woocommerce-connections.pg.test.ts (migrations 20260806170000_woocommerce_connections,
20260811073422 multi-store, 20260907143000_woocommerce_activation_gate and
20260907150000_woocommerce_browser_confirmation_server_only): members reach their own company's connections, a store is active
at one company at most, no way to delete a connection, and an active row needs the keys and the browser confirmation, both of
which only the server brings together.

Accounted's RLS policies are, in Fortknox (PLAN 4.1 step 4, 4.2): the SELECT policy is the CompanyScoped hook (company_scope),
the INSERT policy the kept aa_enforce_company_writer_role trigger. The missing DELETE policy was a grant of the database role:
here a member's one way to end a connection is the disconnect route, which flips the status. The conditional flip Accounted's
test spelled out in SQL is the ported activate_if_complete itself."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.user import User
from api.models.webshops import WoocommerceConnection
from api.tests.fixtures.pg import Seeded, as_user, refused, seed_company
from api.tests.webshops.conftest import insert, row
from api.tests.webshops.woocommerce_world import World
from api.woocommerce.connect import activate_if_complete
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TABLE = "woocommerce_connections"
KEYS = {"consumer_key_encrypted": "enc:k", "consumer_secret_encrypted": "enc:s"}


def unique_store(label: str) -> str:
  return f"https://{label}-{uuid4()}.example.se"


def confirmed() -> dict[str, datetime]:
  return {"browser_confirmed_at": datetime.now(UTC)}


async def connect(session: AsyncSession, s: Seeded, store_url: str, status: str, **columns: Any) -> UUID:
  return await insert(session, TABLE, company_id=s.company_id, user_id=s.user_id, store_url=store_url, status=status, **columns)


async def active(session: AsyncSession, s: Seeded, store_url: str) -> UUID:
  return await connect(session, s, store_url, "active", **KEYS, **confirmed())


async def pending(session: AsyncSession, label: str) -> tuple[Seeded, UUID]:
  s = await seed_company(session)
  return s, await connect(session, s, unique_store(label), "pending", oauth_state=uuid4())


async def change(session: AsyncSession, connection: UUID, **columns: Any) -> int:
  assignments = ", ".join(f"{c} = :{c}" for c in columns)
  result = await session.execute(text(f"UPDATE {TABLE} SET {assignments} WHERE id = :id"), {"id": connection, **columns})
  return result.rowcount  # type: ignore[attr-defined]


class TestWoocommerceConnections:
  async def test_a_member_can_insert_and_read_their_company_connection(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with as_user(session, s.user_id, s.company_id):
      await connect(session, s, "https://shop.example.se", "pending", oauth_state=uuid4())
    async with company_scope(session, s.user_id, s.company_id):
      rows = (await session.execute(select(WoocommerceConnection.status, WoocommerceConnection.store_url))).all()
    assert [tuple(r) for r in rows] == [("pending", "https://shop.example.se")]

  async def test_a_non_member_sees_nothing_and_cannot_insert_for_a_foreign_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await active(session, s, unique_store("foreign"))
    outsider = await seed_company(session)
    async with company_scope(session, outsider.user_id, s.company_id):
      assert (await session.execute(select(WoocommerceConnection.id))).all() == []
    async with as_user(session, outsider.user_id, s.company_id):
      async with refused(session, "row-level security") as refusal:
        await insert(session, TABLE, company_id=s.company_id, user_id=outsider.user_id, store_url="https://intruder.example.se", status="pending")
    assert refusal.sqlstate == "42501"

  async def test_a_company_may_hold_several_active_connections(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    stores = {await active(session, s, unique_store("store-one")), await active(session, s, unique_store("store-two"))}
    async with company_scope(session, s.user_id, s.company_id):
      rows = await session.execute(select(WoocommerceConnection.id).where(WoocommerceConnection.status == "active"))
      assert set(rows.scalars()) == stores

  async def test_a_store_may_be_actively_connected_to_at_most_one_company(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    shared = unique_store("shared")
    await active(session, a, shared)
    async with refused(session) as refusal:
      await active(session, b, shared)
    assert refusal.sqlstate == "23505"
    # A revoked row for the same store is fine (history is kept).
    revoked = await connect(session, b, shared, "revoked")
    assert (await row(session, TABLE, revoked))["status"] == "revoked"

  async def test_a_member_cannot_delete_a_connection_revoke_is_a_status_flip(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    world = World(session, company, user, monkeypatch)
    connection = await world.connect()
    assert (await world.call("DELETE", "/disconnect", {})).status_code == 200
    assert [(r["id"], r["status"]) for r in await world.connections()] == [(connection, "revoked")]


class TestActivationGate:
  async def test_refuses_an_active_row_that_has_keys_but_no_browser_confirmation(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session) as refusal:
      await connect(session, s, unique_store("keys-only"), "active", **KEYS)
    assert refusal.sqlstate == "23514"

  async def test_refuses_an_active_row_that_has_a_browser_confirmation_but_no_keys(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session) as refusal:
      await connect(session, s, unique_store("browser-only"), "active", **confirmed())
    assert refusal.sqlstate == "23514"

  async def test_lets_each_leg_stage_its_own_signal_and_the_conditional_flip_activates_exactly_once(self, session: AsyncSession) -> None:
    _, connection = await pending(session, "two-legs")
    # Callback leg: keys only. Still pending, so no consumer can select it, and the CHECK refuses a flip.
    await change(session, connection, **KEYS)
    async with refused(session) as refusal:
      await change(session, connection, status="active")
    assert refusal.sqlstate == "23514"
    # The application's conditional flip matches zero rows instead of failing: its WHERE carries the same predicate.
    assert (await activate_if_complete(session, connection)).outcome == "incomplete"

    # Return leg: confirmation. Now the flip succeeds, and only once.
    await change(session, connection, **confirmed())
    assert (await activate_if_complete(session, connection)).outcome == "activated"
    assert (await activate_if_complete(session, connection)).outcome == "incomplete"
    stored = await row(session, TABLE, connection)
    assert (stored["status"], stored["oauth_state"]) == ("active", None)

  async def test_never_flips_a_pending_row_older_than_the_handshake_ttl(self, session: AsyncSession) -> None:
    _, connection = await pending(session, "stale")
    # The initiator confirmed early, the keys landed later.
    await change(session, connection, **KEYS, **confirmed(), created_at=datetime.now(UTC) - timedelta(minutes=20))
    assert (await activate_if_complete(session, connection)).outcome == "incomplete"
    assert (await row(session, TABLE, connection))["status"] == "pending"

  async def test_refuses_browser_confirmed_at_from_an_end_user_on_insert_and_on_update(self, session: AsyncSession) -> None:
    s, connection = await pending(session, "server-only")
    await change(session, connection, **KEYS)
    async with as_user(session, s.user_id, s.company_id):
      # A member of the company still cannot supply the signal.
      async with refused(session, "browser_confirmed_at is written by the server only") as update:
        await change(session, connection, **confirmed())
      async with refused(session, "browser_confirmed_at is written by the server only") as inserted:
        await connect(session, s, unique_store("server-only-insert"), "pending", **confirmed())
      # Other columns stay member-writable (the disconnect and supersede paths).
      assert await change(session, connection, error_message="x") == 1
    assert (update.sqlstate, inserted.sqlstate) == ("42501", "42501")
    # The server path (no end user) can.
    await change(session, connection, **confirmed())
    assert (await row(session, TABLE, connection))["browser_confirmed_at"] is not None

  async def test_refuses_an_end_user_moving_a_fully_staged_row_into_active_but_lets_it_leave_active(self, session: AsyncSession) -> None:
    s, connection = await pending(session, "user-activate")
    # Both signals, staged by the server, but past the TTL: the CHECK would pass, the server's conditional flip would not.
    await change(session, connection, **KEYS, **confirmed(), created_at=datetime.now(UTC) - timedelta(minutes=20))
    async with as_user(session, s.user_id, s.company_id):
      async with refused(session, "are activated by the server only") as update:
        await change(session, connection, status="active")
      async with refused(session, "are activated by the server only") as inserted:
        await connect(session, s, unique_store("user-activate-insert"), "active", **KEYS)
    assert (update.sqlstate, inserted.sqlstate) == ("42501", "42501")
    # The server activates; the member may then disconnect (leave active).
    await change(session, connection, status="active", created_at=datetime.now(UTC))
    async with as_user(session, s.user_id, s.company_id):
      assert await change(session, connection, status="revoked", **dict.fromkeys(KEYS)) == 1

  async def test_lets_a_parked_row_drop_its_keys(self, session: AsyncSession) -> None:
    _, connection = await pending(session, "parked")
    await change(session, connection, status="error", oauth_state=None, **dict.fromkeys(KEYS))
    assert (await row(session, TABLE, connection))["status"] == "error"
