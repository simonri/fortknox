"""Port of tests/pg/mail-hunt-file-dedupe.pg.test.ts: the mail-hunt duplicate guard (migration 20260807103000).

A single forward routinely carries several receipts: "Fwd: Kvitton februari" with five attachments is five underlag, not one.
The index before this migration was unique on (company_id, mail_message_id), so filing the first attachment blocked the other
four. Pinned here: one row per attachment, the same attachment refused twice, and the partial predicate keeping the index out
of the way of every other inbox source.
"""

from uuid import uuid4

import pytest
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_hunted(session: AsyncSession, seeded: Seeded, file_key: str) -> None:
  async with session.begin_nested():
    await session.execute(
      text("""
        INSERT INTO invoice_inbox_items (company_id, user_id, source, status, channel_context)
        VALUES (:c, :u, 'mail_hunt', 'received', jsonb_build_object('mail_file_key', CAST(:k AS text)))
      """),
      {"c": seeded.company_id, "u": seeded.user_id, "k": file_key},
    )


async def count_items(session: AsyncSession, seeded: Seeded, source: str) -> int:
  return await scalar(session, "SELECT count(*) FROM invoice_inbox_items WHERE company_id = :c AND source = :s", c=seeded.company_id, s=source)


class TestMailHuntAttachmentDedupe:
  async def test_accepts_every_attachment_on_one_forwarded_message(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    message = uuid4()
    for attachment in "abcde":
      await insert_hunted(session, seeded, f"{message}::{attachment}")
    assert await count_items(session, seeded, "mail_hunt") == 5

  async def test_refuses_the_same_attachment_twice_so_a_re_run_is_idempotent(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    file_key = f"{uuid4()}::att-1"
    await insert_hunted(session, seeded, file_key)
    with pytest.raises(IntegrityError, match="idx_invoice_inbox_mail_file_unique"):
      await insert_hunted(session, seeded, file_key)

  async def test_lets_two_companies_hold_the_same_attachment_independently(self, session: AsyncSession) -> None:
    first, second = await seed_company(session), await seed_company(session)
    file_key = f"{uuid4()}::att-1"
    await insert_hunted(session, first, file_key)
    await insert_hunted(session, second, file_key)
    assert await count_items(session, second, "mail_hunt") == 1

  async def test_leaves_every_other_inbox_source_alone(self, session: AsyncSession) -> None:
    # Uploads and WhatsApp photos carry no file key and must not collide on a shared NULL.
    seeded = await seed_company(session)
    for _ in range(2):
      await session.execute(
        text("INSERT INTO invoice_inbox_items (company_id, user_id, source, status) VALUES (:c, :u, 'email', 'received')"),
        {"c": seeded.company_id, "u": seeded.user_id},
      )
    assert await count_items(session, seeded, "email") == 2

  async def test_is_the_only_unique_index_left_on_the_hunted_mail_key(self, session: AsyncSession) -> None:
    names = await session.scalars(
      text("""
        SELECT indexname FROM pg_indexes WHERE tablename = 'invoice_inbox_items'
           AND indexname IN ('idx_invoice_inbox_mail_file_unique', 'idx_invoice_inbox_mail_message_unique')
      """)
    )
    assert list(names) == ["idx_invoice_inbox_mail_file_unique"]
