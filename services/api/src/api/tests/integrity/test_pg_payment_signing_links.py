"""Port of tests/pg/payment-signing-links.pg.test.ts: who reads and writes a payment signing link.

The select policy is the company filter of list_open_payment_signing_links, and its column grant (no token_hash for a session) what
that answer leaves out. The refused INSERT, UPDATE and DELETE of a session and everything of anon were grants without counterpart
(PLAN 4.1 step 4): the trusted writer's marks are ported."""

import hashlib
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.corporate import PaymentSigningLink
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company
from api.tests.integrity.share_register_rows import member_of, operation
from api.transactions.payments.order_signing_links import consume_payment_signing_link, list_open_payment_signing_links, mark_signing_link_mailed
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def random_hash() -> str:
  return hashlib.sha256(uuid4().bytes).hexdigest()


async def seed_link(session: AsyncSession, company: Seeded, token_hash: str | None = None) -> UUID:
  return await scalar(
    session,
    """INSERT INTO payment_signing_links (company_id, created_by, token_hash, recipient_email, note, order_ids, total_amount, currency)
       VALUES (:c, :u, :hash, 'anna@example.se', 'Oktober', :orders, :total, 'SEK') RETURNING id""",
    c=company.company_id,
    u=company.user_id,
    hash=token_hash or random_hash(),
    orders=[uuid4(), uuid4()],
    total=Decimal("1250.50"),
  )


class TestWhoReadsAndWritesAPaymentSigningLink:
  async def test_lets_every_member_of_the_company_read_its_links_but_never_the_token_hash(self, session: AsyncSession) -> None:
    company, token_hash = await seed_company(session), random_hash()
    link_id = await seed_link(session, company, token_hash)
    for user_id in (company.user_id, await member_of(session, company, "member"), await member_of(session, company, "viewer")):
      async with company_scope(session, user_id, company.company_id):
        links = await list_open_payment_signing_links(operation(session, company, user_id))
      assert [(str(link["signing_link_id"]), link["recipient_email"]) for link in links] == [(str(link_id), "anna@example.se")]
      assert "token_hash" not in links[0]
      assert token_hash not in str(links)

  async def test_hides_a_companys_links_from_the_owner_of_another_company(self, session: AsyncSession) -> None:
    await seed_link(session, await seed_company(session))
    other = await seed_company(session)
    async with company_scope(session, other.user_id, other.company_id):
      assert await list_open_payment_signing_links(operation(session, other, other.user_id)) == []
      assert list(await session.scalars(select(PaymentSigningLink.id))) == []

  async def test_takes_the_marks_of_the_trusted_writer(self, session: AsyncSession) -> None:
    link_id = await seed_link(session, await seed_company(session))
    await mark_signing_link_mailed(session, link_id)
    await consume_payment_signing_link(session, str(link_id))
    row = (await session.execute(text("SELECT mail_sent_at, consumed_at FROM payment_signing_links WHERE id = :id"), {"id": link_id})).one()
    assert None not in tuple(row)

  async def test_defaults_a_link_to_72_hours(self, session: AsyncSession) -> None:
    link_id = await seed_link(session, await seed_company(session))
    hours = await scalar(session, "SELECT extract(epoch FROM (expires_at - created_at)) / 3600 FROM payment_signing_links WHERE id = :id", id=link_id)
    assert round(hours) == 72

  async def test_takes_only_a_sha256_hash_1_to_100_orders_without_a_null_a_positive_total_an_iso_currency_a_short_note_and_never_consumed_and_cancelled(
    self, session: AsyncSession
  ) -> None:
    company = await seed_company(session)

    async def insert(**columns: str) -> None:
      values = {
        "token_hash": f"'{random_hash()}'",
        "order_ids": "ARRAY[gen_random_uuid()]",
        "total_amount": "10",
        "currency": "'SEK'",
        "note": "NULL",
        "consumed_at": "NULL",
        "cancelled_at": "NULL",
        **columns,
      }
      sql = f"INSERT INTO payment_signing_links (company_id, created_by, {', '.join(values)}) VALUES (:c, :u, {', '.join(values.values())})"
      await session.execute(text(sql), {"c": company.company_id, "u": company.user_id})

    refusals: tuple[dict[str, str], ...] = (
      {"token_hash": "'clear-token-by-mistake'"},
      {"order_ids": "CAST('{}' AS uuid[])"},
      {"order_ids": "CAST(ARRAY[gen_random_uuid(), NULL] AS uuid[])"},
      {"order_ids": "(SELECT array_agg(gen_random_uuid()) FROM generate_series(1, 101))"},
      {"total_amount": "0"},
      {"currency": "'sek'"},
      {"note": "repeat('x', 501)"},
      {"consumed_at": "now()", "cancelled_at": "now()"},
    )
    for columns in refusals:
      async with refused(session, "check constraint") as refusal:
        await insert(**columns)
      assert refusal.sqlstate == "23514", columns
    await insert(order_ids="(SELECT array_agg(gen_random_uuid()) FROM generate_series(1, 100))", note="repeat('x', 500)")
