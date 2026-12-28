"""What an SIE import job reads back from its checkpoints and announces (src/lib/import/__tests__/
sie-job-closing-balances, sie-source-vouchers-read and sie-dimension-value-events.test.ts)."""

from collections.abc import AsyncIterator
from datetime import date
from typing import Any

import pytest
import pytest_asyncio
from api.events.bus import event_bus
from api.sie import continuity, import_learning, job_contract
from api.sie import job_preparation as preparation
from api.sie.job_preparation import SNAPSHOT, SNAPSHOT_METADATA, announce_created_dimension_values, plain_job
from api.sie.object_balances import opening_balance_split_refused_notice
from api.tests.bookkeeping.sie_jobs import SieJob
from api.tests.import_export.sie_files import mapping, voucher
from api.tests.import_export.sie_job_kit import job_row, manifest_of, started_job, store_checkpoint
from api.tests.ledger.conftest import insert_dimension, insert_dimension_value
from sqlalchemy import event as sql_event
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest_asyncio.fixture
async def job(session: AsyncSession) -> SieJob:
  return await started_job(session)


@pytest.mark.asyncio
class TestCheckpoints:
  async def test_the_files_closing_balances_come_from_the_metadata_groups(self, session: AsyncSession, job: SieJob) -> None:
    rows = [
      ("openingBalances", {"yearIndex": 0, "account": "1930", "amount": 5100}),
      ("closingBalances", {"yearIndex": -1, "account": "1930", "amount": 5000}),
      ("closingBalances", {"yearIndex": 0, "account": "1930", "amount": 5200}),
    ]
    await store_checkpoint(job, SNAPSHOT, {"parsed": {"closingBalances": [], "openingBalances": []}, "metadataGroups": 1})
    await store_checkpoint(job, SNAPSHOT_METADATA, [{"sourceId": f"{key}:{n}", "key": key, "value": value} for n, (key, value) in enumerate(rows)])
    assert await preparation.read_sie_closing_balances(session, await job_row(job)) == [rows[1][1], rows[2][1]]

  async def test_the_source_vouchers_come_twenty_groups_a_read_in_order_with_their_dates(self, session: AsyncSession, job: SieJob) -> None:
    for number in range(1, 23):
      await store_checkpoint(job, SNAPSHOT + number, [{**voucher("A", number), "date": "2026-02-01T00:00:00.000Z"}])
    row = await job_row(job)
    reads: list[Any] = []

    def reading(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
      if "sie_import_chunks" in statement:
        reads.append(statement)

    engine = (await session.connection()).sync_connection
    sql_event.listen(engine, "before_cursor_execute", reading)
    vouchers = await preparation.read_sie_source_vouchers(session, row, 22)
    sql_event.remove(engine, "before_cursor_execute", reading)
    assert [found["number"] for found in vouchers] == list(range(1, 23))
    assert vouchers[0]["date"] == date(2026, 2, 1)
    assert len(reads) == 2

  async def test_a_missing_group_is_refused(self, session: AsyncSession, job: SieJob) -> None:
    await store_checkpoint(job, SNAPSHOT + 1, [voucher("A", 1)])
    with pytest.raises(RuntimeError, match="SIE source group missing"):
      await preparation.read_sie_source_vouchers(session, await job_row(job), 2)


@pytest.mark.asyncio
class TestCreatedDimensionValues:
  """accounted#193: a value the import created is announced as dimension_value.created; one the company had is not."""

  @pytest_asyncio.fixture
  async def created(self) -> AsyncIterator[list[Any]]:
    seen: list[Any] = []

    async def handler(payload: Any, *_: Any) -> None:
      seen.append(payload)

    unsubscribe = event_bus.on("dimension_value.created", handler)
    yield seen
    unsubscribe()

  @staticmethod
  async def values(job: SieJob, *codes: str) -> None:
    dimension = await insert_dimension(job.session, job.s.company_id, 6, "Projekt")
    await insert_dimension_value(job.session, job.s.company_id, dimension, "OLD")
    for code in codes:
      value = await insert_dimension_value(job.session, job.s.company_id, dimension, code, name="Villa Almgren")
      await job.session.execute(text("UPDATE dimension_values SET created_by_import_id = :i WHERE id = :v"), {"i": job.id, "v": value})

  async def test_the_values_of_this_import_are_announced_with_their_dimension(self, session: AsyncSession, job: SieJob, created: list[Any]) -> None:
    await self.values(job, "1042")
    assert await announce_created_dimension_values(session, plain_job(await job_row(job)), float("inf")) is True
    [told] = created
    value = told.dimension_value
    assert (value.code, value.name, value.sie_dim_no, value.dimension_name, value.is_active) == ("1042", "Villa Almgren", 6, "Projekt", True)
    assert (told.previous_name, told.user_id, told.company_id) == (None, str(job.s.user_id), str(job.s.company_id))

  async def test_nothing_is_announced_when_the_import_created_nothing(self, session: AsyncSession, job: SieJob, created: list[Any]) -> None:
    await self.values(job)
    assert await announce_created_dimension_values(session, plain_job(await job_row(job)), float("inf")) is True
    assert created == []

  async def test_it_goes_on_where_it_stopped(self, session: AsyncSession, job: SieJob, created: list[Any]) -> None:
    await self.values(job, "A", "B", "C")
    row = plain_job(await job_row(job))
    row["manifest"] = {**row["manifest"], "dimensionValuesAnnounced": 1}
    assert await announce_created_dimension_values(session, row, float("inf")) is True
    assert len(created) == 2
    assert (await manifest_of(job))["dimensionValuesAnnounced"] == 3

  async def test_it_stops_when_the_time_is_up(self, session: AsyncSession, job: SieJob, created: list[Any]) -> None:
    await self.values(job, "A")
    assert await announce_created_dimension_values(session, plain_job(await job_row(job)), job_contract.now_ms() - 1) is False
    assert created == []


class TestResultTexts:
  """The import result's sentences that this chunk ports ahead of their own suites."""

  def test_a_difference_is_told_with_its_side_and_an_empty_year_on_its_own(self) -> None:
    differences: Any = continuity.compare_opening_balances({"1930": 100, "3001": 5}, {"1930": {"debit": 150, "credit": 0}, "2440": {"debit": 0, "credit": 25}})
    assert [(row["account"], row["file"], row["books"], row["difference"]) for row in differences] == [("1930", 100, 150, 50), ("2440", 0, -25, -25)]
    warnings, notices = continuity.continuity_notices(differences, no_vouchers={"from": "2025-01-01", "to": "2025-12-31"})
    assert [notice["code"] for notice in notices] == ["sie_ib_differs_from_file", "sie_no_vouchers_past_year"]
    assert notices[0]["params"]["count"] == 2
    assert warnings[0].startswith("Ingående balans följer föregående års utgående balans")
    assert "75,00" in warnings[0]
    [told], [notice] = continuity.continuity_notices(differences, no_vouchers=None, file_opening_off=True)
    assert notice["code"] == "sie_ib_file_differs_from_previous_year"
    assert told.startswith("Filens ingående balans skiljer sig från filens egen utgående balans")

  def test_a_split_too_large_is_told_with_its_lines(self) -> None:
    told, notice = opening_balance_split_refused_notice({"reason": "line_limit", "lines": 2400})
    assert "uppdelningen gav 2400 rader" in told
    assert notice == {"code": "sie_ib_project_split_too_large", "severity": "notice", "params": {"lines": 2400}}

  def test_a_template_learns_the_companys_accounts_and_skips_an_unmapped_voucher(self) -> None:
    vouchers = [voucher("A", 1, ("1910", 100), ("3000", -100)), voucher("A", 2, ("9999", 100), ("3000", -100))]
    learned = import_learning.vouchers_for_learning(vouchers, [mapping("1910", "1930"), mapping("3000", "3001"), mapping("9999", "")])
    assert [[line["account"] for line in entry["lines"]] for entry in learned] == [["1930", "3001"]]
