"""Ports of three invoice_inbox_items schema suites:

- tests/pg/invoice-inbox-kind-hint.pg.test.ts (migration 20260901210000, #2129): the kind_hint CHECK.
- tests/pg/invoice-inbox-processing-status.pg.test.ts (migration 20260813213000): the staged-upload status CHECK.
- tests/pg/invoice-inbox-shared-voucher.pg.test.ts (migration 20260911120500): several underlag may back one
  verifikat, so created_journal_entry_id carries no UNIQUE and the executors' compare-and-set is the guard.
"""

from uuid import UUID

import pytest
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_item(session: AsyncSession, s: Seeded, *, source: str = "upload", **columns: str) -> dict[str, object]:
  names = ", ".join(["company_id", "user_id", "source", *columns])
  values = ", ".join([":c", ":u", ":source", *(f":{k}" for k in columns)])
  row = (
    await session.execute(
      text(f"INSERT INTO invoice_inbox_items ({names}) VALUES ({values}) RETURNING id, status, kind_hint"),
      {"c": s.company_id, "u": s.user_id, "source": source, **columns},
    )
  ).mappings()
  return dict(row.one())


class TestKindHint:
  @pytest.mark.parametrize("hint", ["supplier_invoice", "receipt"])
  async def test_accepts(self, session: AsyncSession, hint: str) -> None:
    s = await seed_company(session)
    assert (await insert_item(session, s, source="email", kind_hint=hint))["kind_hint"] == hint

  async def test_refuses_a_hint_outside_the_two_documented_tags(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, "invoice_inbox_items_kind_hint_check|violates check constraint"):
      await insert_item(session, s, source="email", kind_hint="government_letter")

  async def test_defaults_to_null_when_the_writer_says_nothing(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert (await insert_item(session, s))["kind_hint"] is None


class TestStagedUploadStatus:
  async def test_accepts_the_re_admitted_processing_status(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert (await insert_item(session, s, status="processing"))["status"] == "processing"

  async def test_still_refuses_statuses_outside_the_enum(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    # 'ready' was one of the pre-20260504180000 AI states: it must stay out.
    async with refused(session, "invoice_inbox_items_status_check|violates check constraint"):
      await insert_item(session, s, status="ready")

  async def test_defaults_status_to_received_when_the_writer_says_nothing(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert (await insert_item(session, s))["status"] == "received"


async def claim_item(session: AsyncSession, item_id: object, company_id: UUID, voucher_id: UUID) -> int:
  """The exact CAS shape the executor stamps use (stampInboxItemForLinkedDocument and the create_voucher stamp)."""
  result = await session.execute(
    text("""
      UPDATE invoice_inbox_items SET created_journal_entry_id = :je
       WHERE id = :id AND company_id = :c AND created_journal_entry_id IS NULL AND created_supplier_invoice_id IS NULL
    """),
    {"je": voucher_id, "id": item_id, "c": company_id},
  )
  return result.rowcount  # type: ignore[attr-defined]


class TestSharedVoucher:
  async def test_no_longer_carries_the_unique_on_created_journal_entry_id(self, session: AsyncSession) -> None:
    rows = (
      await session.execute(
        text("SELECT 1 FROM pg_constraint WHERE conname = 'invoice_inbox_items_journal_entry_unique' AND conrelid = 'public.invoice_inbox_items'::regclass")
      )
    ).all()
    assert rows == []

  async def test_lets_two_inbox_items_in_the_same_company_carry_the_same_created_journal_entry_id(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    voucher_id = await insert_posted_journal_entry(session, s, voucher_number=1)
    invoice_item = (await insert_item(session, s, status="received"))["id"]
    payment_item = (await insert_item(session, s, status="received"))["id"]

    assert await claim_item(session, invoice_item, s.company_id, voucher_id) == 1
    assert await claim_item(session, payment_item, s.company_id, voucher_id) == 1

    ids = (
      (
        await session.execute(
          text("SELECT id FROM invoice_inbox_items WHERE company_id = :c AND created_journal_entry_id = :je"), {"c": s.company_id, "je": voucher_id}
        )
      )
      .scalars()
      .all()
    )
    assert sorted(ids) == sorted([invoice_item, payment_item])

  async def test_still_refuses_a_second_claim_of_an_already_stamped_row_through_the_cas_predicate(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    first = await insert_posted_journal_entry(session, s, voucher_number=1)
    second = await insert_posted_journal_entry(session, s, voucher_number=2)
    item = (await insert_item(session, s, status="received"))["id"]

    assert await claim_item(session, item, s.company_id, first) == 1
    assert await claim_item(session, item, s.company_id, second) == 0
    stamped = (await session.execute(text("SELECT created_journal_entry_id FROM invoice_inbox_items WHERE id = :id"), {"id": item})).scalar_one()
    assert stamped == first

  async def test_keeps_a_lookup_index_keyed_on_created_journal_entry_id_alone(self, session: AsyncSession) -> None:
    rows = (
      (
        await session.execute(
          text("""
          SELECT indexdef FROM pg_indexes
           WHERE schemaname = 'public' AND tablename = 'invoice_inbox_items' AND indexname = 'idx_inbox_items_journal_entry_id'
        """)
        )
      )
      .scalars()
      .all()
    )
    assert len(rows) == 1
    assert "(created_journal_entry_id)" in rows[0]
