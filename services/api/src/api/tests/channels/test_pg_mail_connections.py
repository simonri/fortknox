"""Port of tests/pg/mail-connections.pg.test.ts: mail_connections (migration 20260807090000).

A row carries a live, encrypted Gmail refresh token, so in Accounted the table was service-role only: row security without
policies, not even a member of the company could read or write it. Fortknox has no end-user database role (PLAN 4.1 step 4);
the same promise is kept by api.mail.connections, the only door: a summary never carries a token, and another company's
connection cannot be reached. The two cases about the policies themselves (row security on without policies, an insert as a
member) have no counterpart.
"""

import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from api.mail import connections_repository as repository
from api.mail.connections import disconnect, list_connections
from api.tests.channels.conftest import connection_rows, insert_connection
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def address(name: str = "ekonomi") -> str:
  return f"{name}-{uuid4().hex[:8]}@example.test"


async def connect(session: AsyncSession, company_id: UUID, **over: object) -> UUID:
  async with session.begin_nested():
    return await insert_connection(session, company_id, None, **{"email_address": address(), "encrypted_refresh_token": "enc-refresh", **over})


def grant(seeded: Seeded, email_address: str) -> dict[str, object]:
  return {
    "company_id": seeded.company_id,
    "provider": "gmail",
    "email_address": email_address,
    "connected_by": seeded.user_id,
    "encrypted_refresh_token": "enc-new",
    "encrypted_access_token": "enc-access",
    "access_token_expires_at": datetime(2030, 1, 1, tzinfo=UTC),
    "scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
  }


class TestTheServerOnlyDoor:
  async def test_shows_the_company_its_mailbox_without_the_grant(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    connection = await connect(session, seeded.company_id, encrypted_access_token="enc-access")
    [summary] = await list_connections(session, seeded.company_id)
    assert summary["id"] == connection
    assert "enc-" not in json.dumps(summary, default=str)
    assert not [key for key in summary if "token" in key]

  async def test_lets_another_company_end_nothing_and_leaves_the_row_intact(self, session: AsyncSession) -> None:
    seeded, other = await seed_company(session), await seed_company(session)
    connection = await connect(session, seeded.company_id)
    await disconnect(session, other.company_id, connection, other.user_id)
    assert (await repository.delete(session, other.company_id, connection)).error is None
    [row] = await connection_rows(session, seeded.company_id)
    assert (row["id"], row["encrypted_refresh_token"], row["status"]) == (connection, "enc-refresh", "active")

  async def test_lets_the_server_read_write_and_delete(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    [saved] = (await repository.upsert_grant(session, grant(seeded, address("service")))).rows
    await repository.park(session, saved["id"], "scope_missing", datetime.now(UTC), None)
    [row] = await connection_rows(session, seeded.company_id)
    assert (row["status"], row["last_error_code"]) == ("needs_reconsent", "scope_missing")
    await repository.delete(session, seeded.company_id, saved["id"])
    assert await connection_rows(session, seeded.company_id) == []


class TestSchema:
  async def test_bumps_updated_at_on_every_update(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    connection = await connect(session, seeded.company_id, updated_at=datetime(2026, 1, 1, tzinfo=UTC))
    await repository.touch_searched(session, connection, datetime.now(UTC))
    assert await scalar(session, "SELECT updated_at > '2026-01-01T00:00:00Z'::timestamptz FROM mail_connections WHERE id = :id", id=connection) is True

  async def test_accepts_only_the_providers_and_statuses_the_code_knows(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    with pytest.raises(IntegrityError, match="mail_connections_provider_check"):
      await connect(session, company_id, provider="outlook")
    with pytest.raises(IntegrityError, match="mail_connections_status_check"):
      await connect(session, company_id, status="paused")
    for status in ("active", "needs_reconsent", "revoked"):
      await connect(session, company_id, status=status)
    await connect(session, company_id, provider="microsoft")
    assert len(await connection_rows(session, company_id)) == 4

  async def test_holds_one_row_per_mailbox_provider_and_company(self, session: AsyncSession) -> None:
    company_id, other_company_id = (await seed_company(session)).company_id, (await seed_company(session)).company_id
    shared = address("shared")
    await connect(session, company_id, email_address=shared)
    with pytest.raises(IntegrityError, match="idx_mail_connections_identity"):
      await connect(session, company_id, email_address=shared)
    # The same mailbox for another company, or under another provider, is a different connection.
    await connect(session, other_company_id, email_address=shared)
    await connect(session, company_id, email_address=shared, provider="microsoft")
    assert await scalar(session, "SELECT count(*) FROM mail_connections WHERE email_address = :e", e=shared) == 3

  async def test_makes_the_reconnect_upsert_refresh_the_existing_row_instead_of_adding_a_twin(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    mailbox = address("reconnect")
    connection = await connect(session, seeded.company_id, email_address=mailbox, status="needs_reconsent")
    assert (await repository.upsert_grant(session, grant(seeded, mailbox))).error is None
    rows = await session.execute(
      text("SELECT id, status, encrypted_refresh_token FROM mail_connections WHERE company_id = :c AND email_address = :e"),
      {"c": seeded.company_id, "e": mailbox},
    )
    assert [tuple(row) for row in rows] == [(connection, "active", "enc-new")]
