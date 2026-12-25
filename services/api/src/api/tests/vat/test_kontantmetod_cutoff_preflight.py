"""Port of src/lib/vat/__tests__/kontantmetod-cutoff-preflight.test.ts. The lock verdict is api.public_v1's, faked per date
as the TS suite mocked it; the filings are the recorded deadlines of a real company."""

import re
from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio
from api.public_v1 import service as public_v1
from api.tests.vat.conftest import Filer
from api.vat import filing_record_store
from api.vat.kontantmetod_cutoff_preflight import KontantmetodCutoffPreflight, kontantmetod_cutoff_preflight, kontantmetod_cutoff_write_dates

Q4 = {"tax_period": "2026-Q4", "period_start": "2026-10-01", "period_end": "2026-12-31", "filed_on": "2027-02-12"}
Q1 = {"tax_period": "2027-Q1", "period_start": "2027-01-01", "period_end": "2027-03-31", "filed_on": "2027-05-12"}


@dataclass(frozen=True)
class Correction:
  entry_date: str


def test_write_dates_list_period_end_only_when_something_is_carried() -> None:
  corrections = [Correction("2027-02-01"), Correction("2027-01-14"), Correction("2027-01-14")]
  assert kontantmetod_cutoff_write_dates("2026-12-31", [object()], corrections) == ["2026-12-31", "2027-01-14", "2027-02-01"]
  assert kontantmetod_cutoff_write_dates("2026-12-31", [], corrections[1:]) == ["2027-01-14"]
  assert kontantmetod_cutoff_write_dates("2026-12-31", [], []) == []


@pytest.mark.asyncio
class TestKontantmetodCutoffPreflight:
  @pytest_asyncio.fixture(autouse=True)
  async def _doors(self, filer: Filer, monkeypatch: pytest.MonkeyPatch) -> None:
    self.filer = filer
    self.verdicts: dict[str, dict[str, Any]] = {}
    self.lock_reads: list[str] = []
    self.filing_reads = 0
    read = filing_record_store.list_vat_filings

    async def check(session: Any, company_id: Any, date: str) -> dict[str, Any]:
      self.lock_reads.append(date)
      return self.verdicts.get(date, {"locked": False})

    async def counted(*args: Any) -> Any:
      self.filing_reads += 1
      return await read(*args)

    monkeypatch.setattr(public_v1, "check_period_lock", check)
    monkeypatch.setattr(filing_record_store, "list_vat_filings", counted)
    await filer.years(("2026-01-01", "2026-12-31"), ("2027-01-01", "2027-12-31"))

  async def filed(self, *periods: dict[str, str]) -> None:
    for period in periods:
      await self.filer.deadline(
        tax_period=period["tax_period"], due_date=period["filed_on"], is_completed=True, completed_at=f"{period['filed_on']}T10:00:00+00:00", status="submitted"
      )

  async def run(self, *dates: str, **options: Any) -> KontantmetodCutoffPreflight:
    return await kontantmetod_cutoff_preflight(self.filer.session, self.filer.company_id, dates=dates, **options)

  async def test_passes_with_nothing_to_amend_when_every_date_is_open_and_unfiled(self) -> None:
    assert await self.run("2026-12-31", "2027-01-14") == {"ok": True, "amended_vat_periods_required": []}
    assert self.lock_reads == ["2026-12-31", "2027-01-14"]

  async def test_refuses_a_locked_period_end(self) -> None:
    self.verdicts["2026-12-31"] = {"locked": True, "reason": "period_is_closed", "fiscal_period_id": "fp-1"}
    assert await self.run("2026-12-31", "2027-01-14") == {
      "ok": False,
      "code": "KONTANTMETOD_CUTOFF_PERIOD_LOCKED",
      "date": "2026-12-31",
      "reason": "period_is_closed",
      "message_sv": "Kontantmetodens bokslutsavgränsning behöver bokföra den 2026-12-31, men räkenskapsåret är stängt. "
      + "Flytta tillbaka låsdatumet för bokföringen eller lås upp perioden och försök igen.",
      "message_en": "The kontantmetoden cut-off has to book on 2026-12-31, which is locked (period_is_closed). "
      + "Move the company lock date back (the settings ask you to acknowledge any filed VAT period it reopens) "
      + "or unlock the fiscal period, then stage the cut-off again.",
    }
    assert self.filing_reads == 0

  async def test_refuses_a_locked_correction_date_naming_it(self) -> None:
    self.verdicts["2027-01-14"] = {"locked": True, "reason": "company_lock_date_covers"}
    result = await self.run("2026-12-31", "2027-01-14")
    assert result["ok"] is False
    assert result["code"] == "KONTANTMETOD_CUTOFF_PERIOD_LOCKED"
    assert result["date"] == "2027-01-14"
    assert "2027-01-14" in result["message_sv"]
    assert not re.search("[\u2013\u2014]", result["message_sv"])

  async def test_fails_closed_and_asks_for_a_retry_when_the_lock_cannot_be_read(self) -> None:
    self.verdicts["2026-12-31"] = {"locked": True, "reason": "lookup_failed"}
    result = await self.run("2026-12-31")
    assert result["ok"] is False
    assert result["code"] == "KONTANTMETOD_CUTOFF_PERIOD_LOCKED"
    assert result["reason"] == "lookup_failed"
    assert "Försök igen" in result["message_sv"]
    assert "låsdatumet" not in result["message_sv"]
    assert self.filing_reads == 0

  async def test_does_not_read_a_missing_fiscal_period_as_a_lock(self) -> None:
    self.verdicts["2027-01-14"] = {"locked": False, "reason": "no_fiscal_period"}
    assert (await self.run("2027-01-14"))["ok"] is True

  async def test_refuses_a_filed_period_any_date_falls_in(self) -> None:
    await self.filed(Q4, Q1, {"tax_period": "2026-Q3", "filed_on": "2026-11-12"})
    result = await self.run("2026-12-31", "2027-01-14")
    assert result["ok"] is False
    assert result["code"] == "KONTANTMETOD_CUTOFF_VAT_PERIOD_FILED"
    assert result["filed"] == [Q4, Q1]
    assert result["message_sv"] == (
      "Kontantmetodens bokslutsavgränsning ändrar momsen i en momsperiod som redan är deklarerad: "
      + "2026-Q4 (inlämnad 2027-02-12), 2027-Q1 (inlämnad 2027-05-12). Bekräfta perioden för att bokföra ändå; "
      + "lämna sedan en rättad momsdeklaration för perioden."
    )

  async def test_passes_once_every_hit_is_acknowledged_and_returns_them_to_amend(self) -> None:
    await self.filed(Q4)
    partly = await self.run("2026-12-31", acknowledged_filed_vat_periods=["2026-Q3"])
    assert partly["ok"] is False
    assert partly["code"] == "KONTANTMETOD_CUTOFF_VAT_PERIOD_FILED"
    assert await self.run("2026-12-31", acknowledged_filed_vat_periods=["2026-Q4"]) == {"ok": True, "amended_vat_periods_required": [Q4]}

  async def test_reads_nothing_when_there_is_nothing_to_write(self) -> None:
    assert await self.run() == {"ok": True, "amended_vat_periods_required": []}
    assert (self.lock_reads, self.filing_reads) == ([], 0)

  async def test_reports_a_filed_period_holding_a_manual_correction_date(self) -> None:
    # A payment verifikat the cut-off cannot correct by rule declared the moms again in its own VAT period; when that period is
    # filed the user must learn it needs a rättad momsdeklaration. Never refused, never lock-checked.
    await self.filed(Q1)
    self.verdicts["2027-02-01"] = {"locked": True, "reason": "company_lock_date_covers"}
    amended = {"ok": True, "amended_vat_periods_required": [Q1]}
    assert await self.run("2026-12-31", manual_correction_dates=["2027-02-01"]) == amended
    assert self.lock_reads == ["2026-12-31"]
    # Manual dates alone still read the filings.
    assert await self.run(manual_correction_dates=["2027-02-01"]) == amended
