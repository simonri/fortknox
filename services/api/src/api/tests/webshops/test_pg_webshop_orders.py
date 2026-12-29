"""Port of tests/pg/webshop-orders.pg.test.ts (migrations 20260811073315_webshop_orders, 20260811073333_webshop_store_settings,
20260811073416_journal_source_type_webshop_order, 20260916190000 and 20260916200000 on the invoice link, 20261023065754
country_account_rules): the orders' tenancy and external id, the financial freeze and the journal and invoice links' immutability
(the kept enforce_webshop_order_financial_freeze and release_webshop_order_on_invoice_cancel triggers), the webshop_order
source type, and the store settings.

Accounted's RLS policies are, in Fortknox (PLAN 4.1 step 4, 4.2): the USING halves are the CompanyScoped hook (company_scope),
the settings' WITH CHECK the kept aa_enforce_company_writer_role trigger. That members neither insert nor delete orders was the
authenticated database role without such policies: here no route does either."""

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.companies.scoping import company_scope
from api.models.user import User
from api.models.webshops import WebshopOrder, WebshopStoreSetting
from api.tests.fixtures.pg import Seeded, as_user, insert_draft_journal_entry, insert_posted_journal_entry, refused, scalar, seed_company
from api.tests.webshops.conftest import insert, row
from api.tests.webshops.order_rows import insert_order
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FROZEN = r"(?i)financial fields are frozen"
SWISH_TO_1930 = json.dumps({"swish": {"mode": "book", "account": "1930"}})


def unique_external_id(label: str) -> str:
  return f"woo_test-{label}-{uuid4()}.example.se_order_1001"


async def order(session: AsyncSession, s: Seeded, *, external_id: str | None = None, journal_entry_id: UUID | None = None) -> UUID:
  return await insert(
    session,
    "webshop_orders",
    company_id=s.company_id,
    user_id=s.user_id,
    platform="woocommerce",
    store_scope="butik.example.se",
    row_type="order",
    external_id=external_id or unique_external_id("order"),
    platform_order_id="1001",
    order_number="1001",
    status="processing",
    is_paid=True,
    order_date=date(2026, 8, 1),
    paid_date=date(2026, 8, 1),
    currency="SEK",
    total=Decimal(500),
    total_tax=Decimal(100),
    total_sek=Decimal(500),
    exchange_rate=Decimal(1),
    vat_breakdown=json.dumps([{"rate": 25, "net": 400, "tax": 100}]),
    payment_method="swish",
    journal_entry_id=journal_entry_id,
  )


async def change(session: AsyncSession, order_id: UUID, assignments: str, **params: Any) -> int:
  result = await session.execute(text(f"UPDATE webshop_orders SET {assignments} WHERE id = :id"), {"id": order_id, **params})
  return result.rowcount  # type: ignore[attr-defined]


async def draft(session: AsyncSession, s: Seeded) -> UUID:
  return await insert_draft_journal_entry(session, s, source_type="webshop_order")


async def posted(session: AsyncSession, s: Seeded, voucher_number: int) -> UUID:
  return await insert_posted_journal_entry(session, s, voucher_number=voucher_number, source_type="webshop_order")


class TestTenancy:
  async def test_a_member_reads_and_updates_own_company_rows(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    order_id = await order(session, s)
    async with company_scope(session, s.user_id, s.company_id):
      rows = (await session.execute(select(WebshopOrder.status, WebshopOrder.payment_method))).all()
      assert [tuple(r) for r in rows] == [("processing", "swish")]
      # The booking route writes back journal_entry_id.
      assert await change(session, order_id, "status = 'completed'") == 1

  async def test_a_member_neither_inserts_nor_deletes_an_order(self, session: AsyncSession, client: httpx.AsyncClient, company: UUID, user: User) -> None:
    """Accounted had no DELETE policy (order rows are accounting underlag) and no INSERT policy (the sync's)."""
    order_id = await insert_order(session, company, user)
    assert (await client.get("/webshop-orders")).status_code == 200
    assert (await client.post("/webshop-orders", json={"platform": "woocommerce", "external_id": "x"})).status_code == 405
    assert (await client.delete("/webshop-orders")).status_code == 405
    assert (await client.delete(f"/webshop-orders/{order_id}")).status_code == 404
    assert await scalar(session, "SELECT count(*) FROM webshop_orders WHERE company_id = :c", c=company) == 1

  async def test_a_non_member_sees_nothing_and_cannot_update_foreign_rows(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    order_id = await order(session, s)
    outsider = await seed_company(session)
    hack = update(WebshopOrder).where(WebshopOrder.id == order_id).values(status="hacked").execution_options(synchronize_session=False)
    for company_id in (s.company_id, outsider.company_id):
      async with company_scope(session, outsider.user_id, company_id):
        assert (await session.execute(select(WebshopOrder.id))).all() == []
        assert (await session.execute(hack)).rowcount == 0  # type: ignore[attr-defined]
    assert (await row(session, "webshop_orders", order_id))["status"] == "processing"

  async def test_the_external_id_is_unique_per_company_but_not_across_companies(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    external_id = unique_external_id("dedup")
    await order(session, a, external_id=external_id)
    async with refused(session) as refusal:
      await order(session, a, external_id=external_id)
    assert refusal.sqlstate == "23505"
    other = await order(session, b, external_id=external_id)
    assert (await row(session, "webshop_orders", other))["external_id"] == external_id


class TestFinancialFreeze:
  async def test_rejects_money_field_updates_once_booked_and_allows_status_updates(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    order_id = await order(session, s, journal_entry_id=await draft(session, s))
    for assignment in ("total = 600.00", "paid_date = '2026-08-02'"):
      async with refused(session, FROZEN):
        await change(session, order_id, assignment)
    # Non-financial fields keep syncing on frozen rows, the destination country included (crm#1032).
    safe = "status = 'refunded', refunded_total = 500.00, remote_changed_after_freeze = true, customer_country = 'DK'"
    assert await change(session, order_id, safe) == 1

  async def test_leaves_unbooked_rows_fully_mutable(self, session: AsyncSession) -> None:
    order_id = await order(session, await seed_company(session))
    assert await change(session, order_id, "total = 750.00, total_sek = 750.00") == 1

  async def test_allows_unlinking_while_the_entry_is_still_a_draft(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    order_id = await order(session, s, journal_entry_id=await draft(session, s))
    assert await change(session, order_id, "journal_entry_id = NULL") == 1

  async def test_freezes_financial_fields_while_manually_marked_as_booked_and_unmark_restores_mutability(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    order_id = await order(session, s)
    assert await change(session, order_id, "manually_booked_at = now(), manually_booked_by = :u", u=s.user_id) == 1
    for assignment in ("total = 600.00", """line_items = jsonb_build_array(jsonb_build_object('name', 'x'))"""):
      async with refused(session, FROZEN):
        await change(session, order_id, assignment)
    # Safe sync fields still pass (drift flagging keeps working).
    assert await change(session, order_id, "status = 'completed', remote_changed_after_freeze = true") == 1
    # Unmark is the escape hatch, after which the row is fully mutable again.
    assert await change(session, order_id, "manually_booked_at = NULL, manually_booked_by = NULL, manually_booked_journal_entry_id = NULL") == 1
    assert await change(session, order_id, "total = 600.00, total_sek = 600.00") == 1

  async def test_lets_many_rows_share_one_verifikat_each_frozen_once_posted(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    draft_id = await draft(session, s)
    orders = [await order(session, s), await order(session, s)]
    claim = text("UPDATE webshop_orders SET journal_entry_id = :je WHERE id = ANY(:ids) AND journal_entry_id IS NULL")
    assert (await session.execute(claim, {"je": draft_id, "ids": orders})).rowcount == 2  # type: ignore[attr-defined]
    # A lost race releases every claim in one statement while still a draft.
    release = text("UPDATE webshop_orders SET journal_entry_id = NULL WHERE journal_entry_id = :je")
    assert (await session.execute(release, {"je": draft_id})).rowcount == 2  # type: ignore[attr-defined]

    await session.execute(claim, {"je": await posted(session, s, 4712), "ids": orders})
    for order_id in orders:
      async with refused(session, FROZEN):
        await change(session, order_id, "total = 600.00")
      async with refused(session, r"(?i)journal link is immutable"):
        await change(session, order_id, "journal_entry_id = NULL")

  async def test_rejects_clearing_the_journal_link_once_the_entry_is_posted(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    order_id = await order(session, s, journal_entry_id=await posted(session, s, 4711))
    async with refused(session, r"(?i)journal link is immutable"):
      await change(session, order_id, "journal_entry_id = NULL")


async def test_journal_entries_accept_source_type_webshop_order(session: AsyncSession) -> None:
  entry = await draft(session, await seed_company(session))
  assert await scalar(session, "SELECT source_type FROM journal_entries WHERE id = :id", id=entry) == "webshop_order"


async def store_settings(session: AsyncSession, s: Seeded, store_scope: str, **columns: Any) -> UUID:
  values = {"company_id": s.company_id, "user_id": s.user_id, "platform": "woocommerce", "store_scope": store_scope, **columns}
  return await insert(session, "webshop_store_settings", **values)


class TestStoreSettings:
  async def test_members_insert_read_and_update_their_mapping_and_outsiders_see_nothing(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    store = f"butik-{uuid4()}.example.se"
    settings_id = await store_settings(session, s, store, payment_method_account_map=SWISH_TO_1930)
    async with as_user(session, s.user_id, s.company_id):
      member_store = await store_settings(session, s, f"butik-member-{uuid4()}.example.se", payment_method_account_map=SWISH_TO_1930)
    to_1580 = {"swish": {"mode": "book", "account": "1580"}}
    async with company_scope(session, s.user_id, s.company_id):
      assert set((await session.execute(select(WebshopStoreSetting.id))).scalars()) == {settings_id, member_store}
      statement = update(WebshopStoreSetting).where(WebshopStoreSetting.store_scope == store).values(payment_method_account_map=to_1580)
      assert (await session.execute(statement.execution_options(synchronize_session=False))).rowcount == 1  # type: ignore[attr-defined]
    assert (await row(session, "webshop_store_settings", settings_id))["payment_method_account_map"] == to_1580

    # Duplicate (company, platform, store_scope) rejected: the upsert key.
    async with refused(session) as refusal:
      await store_settings(session, s, store)
    assert refusal.sqlstate == "23505"

    outsider = await seed_company(session)
    async with company_scope(session, outsider.user_id, s.company_id):
      assert (await session.execute(select(WebshopStoreSetting.id))).all() == []

  async def test_country_account_rules_defaults_to_an_empty_array_and_only_takes_an_array(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    settings_id = await store_settings(session, s, f"butik-{uuid4()}.myshopify.com", platform="shopify")
    assert (await row(session, "webshop_store_settings", settings_id))["country_account_rules"] == []

    set_rules = text("UPDATE webshop_store_settings SET country_account_rules = CAST(:rules AS jsonb) WHERE id = :id")
    rules = [{"country": "EU", "vat_rate": None, "mode": "accounts", "revenue_account": "3106", "vat_account": "2670"}]
    async with as_user(session, s.user_id, s.company_id):
      assert (await session.execute(set_rules, {"id": settings_id, "rules": json.dumps(rules)})).rowcount == 1  # type: ignore[attr-defined]
    async with refused(session) as refusal:
      await session.execute(set_rules, {"id": settings_id, "rules": json.dumps({"EU": "3106"})})
    assert refusal.sqlstate == "23514"


async def invoice(session: AsyncSession, s: Seeded, status: str, *, numbered: bool = False) -> UUID:
  customer = await insert(session, "customers", user_id=s.user_id, company_id=s.company_id, name="Webshop Cust", customer_type="swedish_business")
  return await insert(
    session,
    "invoices",
    user_id=s.user_id,
    company_id=s.company_id,
    customer_id=customer,
    invoice_date=date(2026, 9, 16),
    due_date=date(2026, 10, 16),
    currency="SEK",
    vat_treatment="standard_25",
    vat_rate=Decimal(25),
    subtotal=Decimal(400),
    vat_amount=Decimal(100),
    total=Decimal(500),
    status=status,
    invoice_number=f"F-{str(uuid4())[:8]}" if numbered else None,
  )


async def linked_order(session: AsyncSession, s: Seeded, invoice_id: UUID) -> UUID:
  order_id = await order(session, s)
  await change(session, order_id, "invoice_id = :i", i=invoice_id)
  return order_id


async def invoice_of(session: AsyncSession, order_id: UUID) -> UUID | None:
  return (await row(session, "webshop_orders", order_id))["invoice_id"]


class TestInvoiceLinkRelease:
  """An order is released when its invoice stops being a document, in the same statement (crm#56)."""

  async def test_the_invoice_foreign_key_is_on_delete_set_null(self, session: AsyncSession) -> None:
    rows = await session.execute(
      text("""
        SELECT confdeltype::text FROM pg_constraint
        WHERE conname = 'webshop_orders_invoice_id_fkey' AND conrelid = 'public.webshop_orders'::regclass
      """)
    )
    assert list(rows.scalars()) == ["n"]

  async def test_hard_deleting_an_unnumbered_draft_releases_the_order(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await invoice(session, s, "draft")
    order_id = await linked_order(session, s, invoice_id)
    # The member's session is what DELETE /invoices/{id} runs as.
    async with as_user(session, s.user_id, s.company_id):
      removed = await session.execute(text("DELETE FROM invoices WHERE id = :id RETURNING id"), {"id": invoice_id})
      assert len(removed.all()) == 1
      assert await invoice_of(session, order_id) is None

  async def test_makulering_a_numbered_draft_releases_the_order_in_the_same_statement(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await invoice(session, s, "draft", numbered=True)
    order_id = await linked_order(session, s, invoice_id)
    async with as_user(session, s.user_id, s.company_id):
      cancelled = await session.execute(text("UPDATE invoices SET status = 'cancelled' WHERE id = :id AND status = 'draft'"), {"id": invoice_id})
      assert cancelled.rowcount == 1  # type: ignore[attr-defined]
      assert await invoice_of(session, order_id) is None

  async def test_keeps_the_link_to_a_live_draft_for_a_member(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await invoice(session, s, "draft")
    order_id = await linked_order(session, s, invoice_id)
    async with as_user(session, s.user_id, s.company_id):
      async with refused(session, "still a document"):
        await change(session, order_id, "invoice_id = NULL")
    assert await invoice_of(session, order_id) == invoice_id

  async def test_keeps_the_link_to_a_sent_invoice_immutable(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await invoice(session, s, "sent", numbered=True)
    order_id = await linked_order(session, s, invoice_id)
    async with refused(session, "still a document"):
      await change(session, order_id, "invoice_id = NULL")
    assert await invoice_of(session, order_id) == invoice_id

  async def test_refuses_swapping_the_link_to_another_invoice_even_while_both_are_drafts(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    first, second = await invoice(session, s, "draft"), await invoice(session, s, "draft")
    order_id = await linked_order(session, s, first)
    async with refused(session, "the link is immutable"):
      await change(session, order_id, "invoice_id = :i", i=second)
    assert await invoice_of(session, order_id) == first
