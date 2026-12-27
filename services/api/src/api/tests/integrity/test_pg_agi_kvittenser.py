"""Port of tests/pg/agi-kvittenser.pg.test.ts (20261014150000): every AGI kvittens Skatteverket returned, kept. Members read
their company's receipts and record new ones, viewers and strangers cannot write, a re-read records nothing twice, a
correction's receipt is added beside the original's, and nobody can change or remove a row.

Reads go through the company scope, Accounted's RLS here (PLAN 4.2); the writer role is enforce_company_writer_role's. The one
database role has no missing UPDATE or DELETE privilege, so a member's change meets the append-only trigger instead.
"""

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.models.skatteverket import AgiKvittens
from api.skatteverket.agi_kvittens_history import AgiKvittensRecorder, record_agi_kvittenser
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_user, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORIGINAL = "kvittens-original"
CORRECTION = "kvittens-correction"
UPDATE = text("UPDATE agi_kvittenser SET receipt = '{}'::jsonb WHERE uuid_kvittens = :k")
DELETE = text("DELETE FROM agi_kvittenser WHERE uuid_kvittens = :k")

# supabase/migrations/20261014150000_agi_kvittenser_history.sql, its backfill verbatim.
BACKFILL = r"""
INSERT INTO public.agi_kvittenser
  (company_id, period_year, period_month, uuid_kvittens, signerad_tid, receipt, recorded_by, recorded_at)
SELECT
  d.company_id,
  d.period_year,
  d.period_month,
  d.kvittensnummer,
  CASE
    WHEN d.response_data ->> 'signeradTid' ~ '^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}'
      THEN (d.response_data ->> 'signeradTid')::timestamptz
  END,
  COALESCE(d.response_data, '{}'::jsonb) || jsonb_build_object('uuidKvittens', d.kvittensnummer),
  'backfill',
  COALESCE(d.submitted_at, d.updated_at)
FROM public.agi_declarations d
WHERE d.kvittensnummer IS NOT NULL
  AND length(d.kvittensnummer) > 0
ON CONFLICT (company_id, uuid_kvittens) DO NOTHING;
"""


class Receipts:
  """One company with an owner and a viewer, a stranger to it, and the September 2026 receipts."""

  def __init__(self, session: AsyncSession, seeded: Seeded, viewer: UUID, stranger: UUID) -> None:
    self.session, self.company_id, self.owner, self.viewer, self.stranger = session, seeded.company_id, seeded.user_id, viewer, stranger

  async def record(self, uuid_kvittens: str, signerad_tid: str, by: AgiKvittensRecorder = "interactive") -> str | None:
    receipt = {
      "uuidKvittens": uuid_kvittens,
      "signeradAv": "191212121212",
      "signeradTid": signerad_tid,
      "arbetsgivare": "165561234567",
      "period": "202609",
    }
    return await record_agi_kvittenser(self.session, str(self.company_id), 2026, 9, [receipt], by)

  async def ids(self) -> list[str]:
    rows = await self.session.scalars(
      text("SELECT uuid_kvittens FROM agi_kvittenser WHERE company_id = :c AND period_year = 2026 AND period_month = 9 ORDER BY signerad_tid DESC"),
      {"c": self.company_id},
    )
    return list(rows)

  async def seen_by(self, user_id: UUID) -> list[str]:
    query = select(AgiKvittens.uuid_kvittens).where(AgiKvittens.company_id == self.company_id).order_by(AgiKvittens.signerad_tid.desc())
    async with company_scope(self.session, user_id, self.company_id):
      return list(await self.session.scalars(query))


@pytest_asyncio.fixture
async def receipts(session: AsyncSession) -> Receipts:
  seeded = await seed_company(session)
  viewer = await insert_user(session)
  await insert_company_member(session, seeded.company_id, viewer, "viewer")
  receipts = Receipts(session, seeded, viewer, await insert_user(session))
  assert await receipts.record(ORIGINAL, "2026-10-12T08:00:00Z", by="cron") is None
  return receipts


class TestAgiKvittenser:
  async def test_a_member_records_a_receipt_and_reads_the_period_back(self, receipts: Receipts) -> None:
    async with as_user(receipts.session, receipts.owner, receipts.company_id):
      assert await receipts.record(CORRECTION, "2026-10-20T09:00:00Z") is None
    assert await receipts.seen_by(receipts.owner) == [CORRECTION, ORIGINAL]

  async def test_adds_a_corrections_receipt_beside_the_originals_and_records_a_re_read_once(self, receipts: Receipts) -> None:
    for uuid_kvittens, signed in ((CORRECTION, "2026-10-25T09:00:00Z"), (CORRECTION, "2026-10-25T09:00:00Z"), (ORIGINAL, "2026-10-12T08:00:00Z")):
      assert await receipts.record(uuid_kvittens, signed) is None
    assert await receipts.ids() == [CORRECTION, ORIGINAL]

  async def test_shows_a_viewer_the_receipts_and_a_stranger_nothing(self, receipts: Receipts) -> None:
    assert await receipts.seen_by(receipts.viewer) == [ORIGINAL]
    assert await receipts.seen_by(receipts.stranger) == []

  async def test_refuses_a_receipt_recorded_by_a_viewer_or_a_stranger(self, receipts: Receipts) -> None:
    for user_id in (receipts.viewer, receipts.stranger):
      async with as_user(receipts.session, user_id, receipts.company_id):
        assert "row-level security" in (await receipts.record(CORRECTION, "2026-10-21T09:00:00Z") or "")
    assert await receipts.ids() == [ORIGINAL]

  async def test_a_member_can_neither_change_nor_remove_a_receipt(self, receipts: Receipts) -> None:
    for statement in (UPDATE, DELETE):
      async with as_user(receipts.session, receipts.owner, receipts.company_id), refused(receipts.session, "append-only"):
        await receipts.session.execute(statement, {"k": ORIGINAL})

  async def test_refuses_update_and_a_direct_delete_with_no_user_behind_them(self, receipts: Receipts) -> None:
    for statement in (UPDATE, DELETE):
      async with refused(receipts.session, "append-only"):
        await receipts.session.execute(statement, {"k": ORIGINAL})
    assert await receipts.ids() == [ORIGINAL]

  async def test_still_refuses_update_under_allow_delete_but_lets_a_delete_through(self, receipts: Receipts) -> None:
    await receipts.session.execute(text("SELECT set_config('gnubok.allow_delete', 'true', true)"))
    async with refused(receipts.session, "append-only"):
      await receipts.session.execute(UPDATE, {"k": ORIGINAL})
    await receipts.session.execute(DELETE, {"k": ORIGINAL})
    assert await receipts.ids() == []

  async def test_the_migrations_backfill_copies_a_declarations_receipt_once_as_stored(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    response_data = {
      "signeradAv": "191212121212",
      "signeradTid": "2026-03-12T07:45:00Z",
      "submittedAtEstimated": False,
      "uuidKvittens": ORIGINAL,
      "reconciledBy": "cron",
    }
    signed = datetime(2026, 3, 12, 7, 45, tzinfo=UTC)
    await session.execute(
      text("""
        INSERT INTO agi_declarations (company_id, user_id, period_year, period_month, xml_content, status, individuppgifter,
          kvittensnummer, submitted_at, response_data)
        VALUES (:c, :u, 2026, 2, '<xml/>', 'submitted', '[]'::jsonb, :k, :at, CAST(:data AS jsonb))
      """),
      {"c": seeded.company_id, "u": seeded.user_id, "k": ORIGINAL, "at": signed, "data": json.dumps(response_data)},
    )
    # An unfiled declaration has nothing to copy.
    await session.execute(
      text("""
        INSERT INTO agi_declarations (company_id, user_id, period_year, period_month, xml_content, individuppgifter)
        VALUES (:c, :u, 2026, 3, '<xml/>', '[]'::jsonb)
      """),
      {"c": seeded.company_id, "u": seeded.user_id},
    )
    connection = await session.connection()
    await connection.exec_driver_sql(BACKFILL)
    await connection.exec_driver_sql(BACKFILL)

    rows = await session.execute(
      text("SELECT period_year, period_month, uuid_kvittens, signerad_tid, receipt, recorded_by FROM agi_kvittenser WHERE company_id = :c"),
      {"c": seeded.company_id},
    )
    assert [dict(row) for row in rows.mappings()] == [
      {
        "period_year": 2026,
        "period_month": 2,
        "uuid_kvittens": ORIGINAL,
        "signerad_tid": signed,
        "receipt": response_data,
        "recorded_by": "backfill",
      }
    ]

  @pytest.mark.parametrize(
    ("column", "odd"),
    [
      ("uuid_kvittens", {"uuid": ""}),
      ("receipt", {"receipt": "[]"}),
      ("recorded_by", {"by": "someone"}),
      ("period_month", {"month": 13}),
    ],
  )
  async def test_checks_the_row_shape(self, receipts: Receipts, column: str, odd: dict[str, Any]) -> None:
    values = {"c": receipts.company_id, "month": 9, "uuid": f"kvittens-{uuid4()}", "receipt": "{}", "by": "cron", **odd}
    async with refused(receipts.session, f"agi_kvittenser_{column}_check"):
      await receipts.session.execute(
        text("""
          INSERT INTO agi_kvittenser (company_id, period_year, period_month, uuid_kvittens, receipt, recorded_by)
          VALUES (:c, 2026, :month, :uuid, CAST(:receipt AS jsonb), :by)
        """),
        values,
      )
    assert await scalar(receipts.session, "SELECT count(*) FROM agi_kvittenser WHERE company_id = :c", c=receipts.company_id) == 1
