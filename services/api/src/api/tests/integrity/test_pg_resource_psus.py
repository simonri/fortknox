"""Port of tests/pg/resource-psus.pg.test.ts (bank_connection_psus and payment_batch_psus, 20261014230000).

The PSU-ID a bank consent or a signing's payments were created with, encrypted; gone with its connection or signing.

- run: the server reads, upserts and deletes both; the source CHECK; the cascades.
- dropped (PLAN 4.1 step 4): 'no browser session reaches it, member or not' (both tables). It asserts that the anon and
  authenticated roles are refused; Fortknox has no database roles, and only the open_payments service touches the
  tables.
"""

from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Psus:
  def __init__(self, owner: Seeded, connection_id: UUID, batch_id: UUID) -> None:
    self.owner = owner
    self.connection_id = connection_id
    self.batch_id = batch_id


@pytest_asyncio.fixture
async def psus(session: AsyncSession) -> Psus:
  owner = await seed_company(session)
  connection_id, batch_id = uuid4(), uuid4()
  params = {"conn": connection_id, "batch": batch_id, "c": owner.company_id, "u": owner.user_id, "session_id": f"consent-{connection_id}"}
  await session.execute(
    text("""
      INSERT INTO bank_connections (id, company_id, user_id, provider, aggregator, bic, status, session_id)
      VALUES (:conn, :c, :u, 'open_payments', 'open_payments', 'SWEDSESS', 'pending', :session_id)
    """),
    params,
  )
  await session.execute(
    text("""
      INSERT INTO payment_order_batches (id, company_id, user_id, provider, signing_target, order_count, total_amount, currency)
      VALUES (:batch, :c, :u, 'open_payments', 'payment', 1, 1000, 'SEK')
    """),
    params,
  )
  await session.execute(
    text("INSERT INTO bank_connection_psus (connection_id, company_id, psu_id_enc, source) VALUES (:conn, :c, '\\xc0ffee', 'typed')"), params
  )
  await session.execute(text("INSERT INTO payment_batch_psus (batch_id, company_id, psu_id_enc) VALUES (:batch, :c, '\\xc0ffee')"), params)
  return Psus(owner, connection_id, batch_id)


async def count(session: AsyncSession, table: str, key: str, id_: UUID) -> int:
  return await scalar(session, f"SELECT count(*)::int FROM {table} WHERE {key} = :id", id=id_)


class TestResourcePsus:
  async def test_the_server_reads_upserts_and_deletes_both(self, session: AsyncSession, psus: Psus) -> None:
    row = (
      await session.execute(text("SELECT psu_id_enc, source FROM bank_connection_psus WHERE connection_id = :id"), {"id": psus.connection_id})
    ).one()
    assert (row.psu_id_enc, row.source) == ("\\xc0ffee", "typed")
    await session.execute(
      text("""
        INSERT INTO bank_connection_psus (connection_id, company_id, psu_id_enc, source) VALUES (:conn, :c, '\\xbeef', 'signatory_link')
        ON CONFLICT (connection_id) DO UPDATE SET psu_id_enc = EXCLUDED.psu_id_enc, source = EXCLUDED.source
      """),
      {"conn": psus.connection_id, "c": psus.owner.company_id},
    )
    assert await scalar(session, "SELECT source FROM bank_connection_psus WHERE connection_id = :id", id=psus.connection_id) == "signatory_link"
    assert await count(session, "payment_batch_psus", "batch_id", psus.batch_id) == 1
    await session.execute(text("DELETE FROM payment_batch_psus WHERE batch_id = :id"), {"id": psus.batch_id})
    assert await count(session, "payment_batch_psus", "batch_id", psus.batch_id) == 0

  async def test_refuses_a_source_it_does_not_know(self, session: AsyncSession, psus: Psus) -> None:
    async with refused(session, "check constraint"):
      await session.execute(text("UPDATE bank_connection_psus SET source = 'guessed' WHERE connection_id = :id"), {"id": psus.connection_id})

  async def test_goes_with_its_connection_and_its_signing(self, session: AsyncSession, psus: Psus) -> None:
    await session.execute(text("DELETE FROM bank_connections WHERE id = :id"), {"id": psus.connection_id})
    assert await count(session, "bank_connection_psus", "connection_id", psus.connection_id) == 0
    await session.execute(text("DELETE FROM payment_order_batches WHERE id = :id"), {"id": psus.batch_id})
    assert await count(session, "payment_batch_psus", "batch_id", psus.batch_id) == 0
