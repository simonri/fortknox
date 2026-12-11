"""Port of tests/pg/payment-batch-psu-ip.pg.test.ts: payment_batch_psus.psu_ip_address (20261031210500), the IP
address a signing was started from, sent again on its payments' unattended status reads. Nullable, a single host
address only.

The values are bound as text and cast in SQL, so 'not-an-ip' reaches the server's inet parser as it did over pg.

Dropped under PLAN 4.1 step 4 (2 cases): 'stays service role only' asserted that the anon and authenticated roles
are denied the column and service_role may write it, and 'RLS is unchanged' asserted RLS enabled with no policy.
Fortknox has no client database roles and no RLS (DECISIONS platform.tests.01); payment_batch_psus is read only by
the server's payment code.
"""

from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.tests.fixtures.pg import refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def batch_id(session: AsyncSession) -> UUID:
  owner = await seed_company(session)
  batch = uuid4()
  await session.execute(
    text("""
      INSERT INTO payment_order_batches (id, company_id, user_id, provider, signing_target, order_count, total_amount, currency)
      VALUES (:id, :c, :u, 'open_payments', 'payment', 1, 1000, 'SEK')
    """),
    {"id": batch, "c": owner.company_id, "u": owner.user_id},
  )
  await session.execute(
    text(r"INSERT INTO payment_batch_psus (batch_id, company_id, psu_id_enc) VALUES (:b, :c, '\xc0ffee')"),
    {"b": batch, "c": owner.company_id},
  )
  return batch


async def set_ip(session: AsyncSession, batch: UUID, value: str | None) -> None:
  await session.execute(text("UPDATE payment_batch_psus SET psu_ip_address = CAST(:v AS text)::inet WHERE batch_id = :b"), {"b": batch, "v": value})


async def ip(session: AsyncSession, batch: UUID) -> str | None:
  return (await session.execute(text("SELECT psu_ip_address::text FROM payment_batch_psus WHERE batch_id = :b"), {"b": batch})).scalar_one()


class TestPaymentBatchPsuIpAddress:
  async def test_is_nullable_a_row_kept_before_it_existed_or_without_an_address_reads_null(self, session: AsyncSession, batch_id: UUID) -> None:
    rows = (
      await session.execute(
        text("""
          SELECT is_nullable, data_type FROM information_schema.columns
          WHERE table_schema = 'public' AND table_name = 'payment_batch_psus' AND column_name = 'psu_ip_address'
        """)
      )
    ).all()
    assert [tuple(r) for r in rows] == [("YES", "inet")]
    assert await ip(session, batch_id) is None

  async def test_keeps_an_ipv4_or_ipv6_host_address_and_clears_back_to_null(self, session: AsyncSession, batch_id: UUID) -> None:
    await set_ip(session, batch_id, "203.0.113.10")
    assert await ip(session, batch_id) == "203.0.113.10/32"
    await set_ip(session, batch_id, "2001:db8::1")
    assert await ip(session, batch_id) == "2001:db8::1/128"
    await set_ip(session, batch_id, None)
    assert await ip(session, batch_id) is None

  async def test_refuses_a_network_and_anything_that_is_not_an_address(self, session: AsyncSession, batch_id: UUID) -> None:
    async with refused(session, "payment_batch_psus_ip_is_host"):
      await set_ip(session, batch_id, "10.0.0.0/8")
    async with refused(session, "payment_batch_psus_ip_is_host"):
      await set_ip(session, batch_id, "2001:db8::/32")
    async with refused(session, "(?i)invalid input syntax"):
      await set_ip(session, batch_id, "not-an-ip")
