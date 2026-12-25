"""Port of src/lib/vat/__tests__/filed-period-for-date.test.ts. The reads are the recorded deadlines of a real company."""

from typing import Any

import pytest
from api.tests.vat.conftest import Filer
from api.vat import filing_record_store
from api.vat.filed_period_for_date import FiledVatPeriod, distinct_filed_vat_periods, filed_vat_period_of_date, filed_vat_periods_of_dates


def record(**overrides: Any) -> dict[str, Any]:
  return {
    "deadline_id": "d-1",
    "period_type": "quarterly",
    "year": 2026,
    "period": 3,
    "tax_period": "2026-Q3",
    "period_start": "2026-07-01",
    "period_end": "2026-09-30",
    "filed_on": "2026-11-11",
    "source": "skatteverket",
    "reference": None,
    **overrides,
  }


Q3: FiledVatPeriod = {"tax_period": "2026-Q3", "period_start": "2026-07-01", "period_end": "2026-09-30", "filed_on": "2026-11-11"}


def label(filings: list[dict[str, Any]], date: str) -> str | None:
  period = filed_vat_period_of_date(filings, date)
  return period and period["tax_period"]


class TestFiledVatPeriodOfDate:
  def test_holds_the_first_and_the_last_day_and_neither_neighbour(self) -> None:
    filings = [record()]
    assert filed_vat_period_of_date(filings, "2026-07-01") == Q3
    assert filed_vat_period_of_date(filings, "2026-09-30") == Q3
    assert filed_vat_period_of_date(filings, "2026-06-30") is None
    assert filed_vat_period_of_date(filings, "2026-10-01") is None

  def test_answers_a_helarsmoms_record_by_the_rakenskapsar_it_declares(self) -> None:
    broken = record(period_type="yearly", period=1, tax_period="2025/2026", period_start="2025-07-01", period_end="2026-06-30", filed_on="2026-08-20")
    assert label([broken], "2025-12-31") == "2025/2026"
    assert label([broken], "2026-07-01") is None

  def test_lets_the_record_filed_last_answer_when_two_hold_the_day(self) -> None:
    month = record(deadline_id="d-month", period_type="monthly", period=9, tax_period="2026-09", period_start="2026-09-01", filed_on="2026-10-12")
    assert label([month, record()], "2026-09-15") == "2026-Q3"
    assert label([record(), month], "2026-09-15") == "2026-Q3"

  def test_has_no_answer_when_nothing_is_filed(self) -> None:
    assert filed_vat_period_of_date([], "2026-09-15") is None


@pytest.mark.asyncio
class TestFiledVatPeriodsOfDates:
  async def test_reads_the_filing_record_once_for_every_date(self, filer: Filer, monkeypatch: pytest.MonkeyPatch) -> None:
    await filer.years(("2026-01-01", "2026-12-31"))
    await filer.deadline(tax_period="2026-Q3", due_date="2026-11-12", is_completed=True, completed_at="2026-11-11T10:00:00+00:00", status="submitted")
    reads = []
    read = filing_record_store.list_vat_filings

    async def counted(*args: Any) -> Any:
      reads.append(args)
      return await read(*args)

    monkeypatch.setattr(filing_record_store, "list_vat_filings", counted)
    found = await filed_vat_periods_of_dates(filer.session, filer.company_id, ["2026-08-06", "2026-09-27", "2026-10-20", "2026-08-06"])
    assert len(reads) == 1
    assert sorted(found) == ["2026-08-06", "2026-09-27"]
    assert found["2026-09-27"] == Q3

  async def test_reads_nothing_when_no_date_is_asked(self, filer: Filer, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*args: Any) -> Any:
      raise AssertionError("read")

    monkeypatch.setattr(filing_record_store, "list_vat_filings", refuse)
    assert await filed_vat_periods_of_dates(filer.session, filer.company_id, []) == {}
    assert await filed_vat_periods_of_dates(filer.session, filer.company_id, [""]) == {}

  async def test_raises_when_the_filing_record_cannot_be_read(self, filer: Filer, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*args: Any) -> Any:
      raise RuntimeError("deadlines unreadable")

    monkeypatch.setattr(filing_record_store, "list_vat_filings", fail)
    with pytest.raises(RuntimeError, match="deadlines unreadable"):
      await filed_vat_periods_of_dates(filer.session, filer.company_id, ["2026-08-06"])


def test_distinct_periods_are_named_once_earliest_first() -> None:
  q2: FiledVatPeriod = {"tax_period": "2026-Q2", "period_start": "2026-04-01", "period_end": "2026-06-30", "filed_on": "2026-08-17"}
  assert distinct_filed_vat_periods({"2026-09-27": Q3, "2026-05-28": q2, "2026-08-06": Q3}) == [q2, Q3]
