"""Port of src/extensions/general/skatteverket/__tests__/agi-kvittens-history.test.ts, on the real agi_kvittenser."""

from typing import Any

import pytest
import pytest_asyncio
from api.skatteverket.agi_kvittens_history import AgiKvittensRecorder, read_agi_kvittens_receipts, record_agi_kvittenser
from api.tests.banking.conftest import refuse
from api.tests.banking.ingest_world import failing_statement
from api.tests.skatteverket.world import World
from sqlalchemy import text

pytestmark = pytest.mark.asyncio


class Receipts:
  def __init__(self, world: World, company_id: str) -> None:
    self.world, self.company_id = world, company_id

  async def record(self, *kvittenser: dict[str, Any], by: AgiKvittensRecorder = "cron") -> str | None:
    return await record_agi_kvittenser(self.world.session, self.company_id, 2026, 9, kvittenser, by)

  async def read(self) -> list[dict[str, str]]:
    return await read_agi_kvittens_receipts(self.world.session, self.company_id, 2026, 9)

  async def rows(self) -> list[dict[str, Any]]:
    sql = "SELECT period_year, period_month, uuid_kvittens, signerad_tid, receipt, recorded_by FROM agi_kvittenser WHERE company_id = :c"
    return [dict(row) for row in (await self.world.session.execute(text(sql), {"c": self.company_id})).mappings()]


@pytest_asyncio.fixture
async def receipts(world: World) -> Receipts:
  return Receipts(world, await world.company("5560000001"))


class TestRecord:
  async def test_writes_nothing_when_no_kvittens_carries_a_uuid(self, receipts: Receipts) -> None:
    assert await receipts.record({"arbetsgivare": "x"}) is None
    assert await receipts.rows() == []

  async def test_keeps_the_receipt_as_received_and_drops_a_signing_time_postgres_would_refuse(self, receipts: Receipts) -> None:
    odd = {"uuidKvittens": "k-1", "signeradTid": "igår", "signeradAv": "191212121212"}
    assert await receipts.record(odd, by="post-connect") is None
    assert await receipts.rows() == [
      {"period_year": 2026, "period_month": 9, "uuid_kvittens": "k-1", "signerad_tid": None, "receipt": odd, "recorded_by": "post-connect"}
    ]

  async def test_answers_the_database_error(self, receipts: Receipts) -> None:
    async with refuse(receipts.world.session, "agi_kvittenser", "INSERT", "permission denied", "42501"):
      assert await receipts.record({"uuidKvittens": "k-1"}, by="interactive") == "permission denied"
    assert await receipts.rows() == []


class TestRead:
  async def test_maps_rows_to_receipts_preferring_the_signing_time_as_skatteverket_sent_it(self, receipts: Receipts) -> None:
    await receipts.record({"uuidKvittens": "k-1"}, {"uuidKvittens": "k-2", "signeradAv": "191212121212", "signeradTid": "2026-10-02T09:00:00Z"})
    assert await receipts.read() == [
      {"kvittensnummer": "k-2", "signeradAv": "191212121212", "signeradTid": "2026-10-02T09:00:00Z"},
      {"kvittensnummer": "k-1"},
    ]

  async def test_answers_none_when_the_read_fails(self, receipts: Receipts) -> None:
    await receipts.record({"uuidKvittens": "k-1"})
    async with failing_statement(receipts.world.session, "FROM agi_kvittenser"):
      assert await receipts.read() == []
