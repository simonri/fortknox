"""Port of tests/pg/credential-columns.pg.test.ts (20260929173432_withhold_credential_columns_from_end_users.sql, CASA AL1
6.7.1 and 7.3.2).

Accounted withheld credential columns from the end-user roles (anon, authenticated) with column-level grants, because
supabase-js let a signed-in browser select any column RLS allowed. Fortknox has no such roles and no grants
(PLAN 4.1 step 4): the database is reached only by the API, whose response schemas decide which columns leave the
server. Dropped for that reason: 'no end-user role reads a credential column; the service role does', 'authenticated
reads every other column, so a new column needs its grant', 'no end-user role holds table-level SELECT', 'tables
holding a plaintext signing secret are written by the server only', 'sweep: no other credential-shaped column in
public is readable by members', 'is refused every credential column, named or through *', 'still reads every other
column of its company rows' and 'cannot insert or update a webhook or a Bolagsverket subscription, even as owner'.
The read side moves to the API response schemas, which must never serialize these columns. The write side, Accounted's
SERVER_WRITTEN_ONLY (webhooks.secret and bolagsverket_subscriptions.auth_secret only ever hold a server-generated
value), moves to the events and company_lookup request schemas and services, which must generate these secrets and
accept none from the client (FOLLOWUPS, DECISIONS 2026-11-15).

Kept, on the one server path: the dashboard's head count, the session write the app makes on calendar_feeds, and
every secret reading back unchanged.
"""

from uuid import uuid4

import pytest
from api.tests.fixtures.pg import Seeded, as_user, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# The credential columns per table (Accounted's WITHHELD registry).
WITHHELD: dict[str, tuple[str, ...]] = {
  "webhooks": ("secret",),
  "invoice_reminders": ("action_token",),
  "calendar_feeds": ("feed_token",),
  "skatteverket_tokens": ("access_token", "refresh_token"),
  "shopify_connections": ("client_id_encrypted", "client_secret_encrypted"),
  "woocommerce_connections": ("consumer_key_encrypted", "consumer_secret_encrypted"),
  "zettle_connections": ("refresh_token_encrypted",),
  "bolagsverket_subscriptions": ("auth_secret",),
}


def seeded_values(tag: str) -> dict[str, dict[str, str]]:
  return {
    "webhooks": {"secret": f"whsec-{tag}"},
    "invoice_reminders": {"action_token": f"reminder-bearer-{tag}"},
    "calendar_feeds": {"feed_token": f"feed-bearer-{tag}"},
    "skatteverket_tokens": {"access_token": f"enc-access-{tag}", "refresh_token": f"enc-refresh-{tag}"},
    "shopify_connections": {"client_id_encrypted": f"enc-client-id-{tag}", "client_secret_encrypted": f"enc-client-secret-{tag}"},
    "woocommerce_connections": {"consumer_key_encrypted": f"enc-ck-{tag}", "consumer_secret_encrypted": f"enc-cs-{tag}"},
    "zettle_connections": {"refresh_token_encrypted": f"enc-zettle-refresh-{tag}"},
    "bolagsverket_subscriptions": {"auth_secret": f"bv-delivery-secret-{tag}"},
  }


async def seed(session: AsyncSession) -> tuple[Seeded, dict[str, dict[str, str]]]:
  seeded = await seed_company(session)
  values = seeded_values(uuid4().hex[:8])
  owner, company = seeded.user_id, seeded.company_id
  short = str(company)[:8]
  invoice_id = uuid4()

  async def run(sql: str, **params: object) -> None:
    await session.execute(text(sql), {"u": owner, "c": company, **params})

  await run(
    "INSERT INTO webhooks (company_id, event_type, webhook_url, secret, name) VALUES (:c, 'invoice.created', 'https://hooks.example.test/in', :s, 'Bokföring')",
    s=values["webhooks"]["secret"],
  )
  await run(
    """INSERT INTO invoices (id, user_id, company_id, invoice_number, invoice_date, due_date, status)
       VALUES (:id, :u, :c, :n, '2026-08-01', '2026-08-31', 'sent')""",
    id=invoice_id,
    n=f"F-{str(invoice_id)[:8]}",
  )
  await run(
    "INSERT INTO invoice_reminders (invoice_id, user_id, company_id, reminder_level, email_to, action_token) VALUES (:i, :u, :c, 1, 'kund@example.test', :t)",
    i=invoice_id,
    t=values["invoice_reminders"]["action_token"],
  )
  await run("INSERT INTO calendar_feeds (user_id, company_id, feed_token) VALUES (:u, :c, :t)", t=values["calendar_feeds"]["feed_token"])
  await run(
    "INSERT INTO skatteverket_tokens (user_id, company_id, access_token, refresh_token, expires_at) VALUES (:u, :c, :a, :r, now() + interval '1 hour')",
    a=values["skatteverket_tokens"]["access_token"],
    r=values["skatteverket_tokens"]["refresh_token"],
  )
  await run(
    """INSERT INTO shopify_connections (company_id, user_id, shop_domain, client_id_encrypted, client_secret_encrypted, status)
       VALUES (:c, :u, :d, :i, :s, 'active')""",
    d=f"s-{short}.myshopify.com",
    i=values["shopify_connections"]["client_id_encrypted"],
    s=values["shopify_connections"]["client_secret_encrypted"],
  )
  await run(
    """INSERT INTO woocommerce_connections (company_id, user_id, store_url, status, consumer_key_encrypted, consumer_secret_encrypted)
       VALUES (:c, :u, :url, 'pending', :k, :s)""",
    url=f"https://w-{short}.example.test",
    k=values["woocommerce_connections"]["consumer_key_encrypted"],
    s=values["woocommerce_connections"]["consumer_secret_encrypted"],
  )
  await run(
    "INSERT INTO zettle_connections (company_id, user_id, refresh_token_encrypted, status) VALUES (:c, :u, :t, 'active')",
    t=values["zettle_connections"]["refresh_token_encrypted"],
  )
  await run(
    """INSERT INTO bolagsverket_subscriptions (company_id, user_id, orgnr, url, auth_secret, environment, expires_at)
       VALUES (:c, :u, '5560001111', 'https://example.test/hook', :s, 'test', now() + interval '6 months')""",
    s=values["bolagsverket_subscriptions"]["auth_secret"],
  )
  return seeded, values


class TestCredentialColumnsThroughTheApi:
  async def test_keeps_the_head_count_the_dashboard_runs_working(self, session: AsyncSession) -> None:
    seeded, _ = await seed(session)
    async with as_user(session, seeded.user_id, seeded.company_id):
      count = await scalar(session, "SELECT count(id) FROM skatteverket_tokens WHERE user_id = :u AND company_id = :c", u=seeded.user_id, c=seeded.company_id)
    assert count == 1

  async def test_keeps_the_session_writes_the_app_makes_on_the_other_tables(self, session: AsyncSession) -> None:
    seeded, _ = await seed(session)
    async with as_user(session, seeded.user_id, seeded.company_id):
      rows = (
        await session.execute(
          text("UPDATE calendar_feeds SET include_invoices = false WHERE company_id = :c RETURNING id, include_invoices"), {"c": seeded.company_id}
        )
      ).all()
    assert len(rows) == 1
    assert rows[0].id is not None
    assert rows[0].include_invoices is False

  async def test_leaves_every_secret_readable_to_the_service_role(self, session: AsyncSession) -> None:
    seeded, values = await seed(session)
    secrets: dict[str, dict[str, str]] = {}
    for table, columns in WITHHELD.items():
      row = (await session.execute(text(f"SELECT {', '.join(columns)} FROM {table} WHERE company_id = :c"), {"c": seeded.company_id})).one()
      secrets[table] = dict(row._mapping)
    assert secrets == values
