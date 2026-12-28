"""Port of src/lib/import/opening-balance/__tests__/cascade.test.ts (14 cases). The TS mocked the engine and queued the
database's answers; here every year has a real ingående balans, and a failure is made to happen in the database."""

from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping import posting_port
from api.bookkeeping.fiscal_year_service import OperationContext
from api.models.user import User
from api.sie.opening_balance import cascade
from api.sie.opening_balance.cascade import CascadeResult, cascade_opening_balance_correction, cascaded_lines, compute_account_deltas
from api.sie.opening_balance.service import set_opening_balances
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.fixtures.pg import insert_fiscal_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs


def _debit(account: str, amount: str, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": Decimal(amount), "credit_amount": Decimal(0), **extra}


def _credit(account: str, amount: str, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": Decimal(0), "credit_amount": Decimal(amount), **extra}


def _stored(line: dict[str, Any], text_: str | None = None, dimensions: dict[str, str] | None = None) -> dict[str, Any]:
  return {**line, "line_description": text_, "dimensions": dimensions}


DELTAS = {"1930": Decimal(-10000), "1630": Decimal(10000)}


class TestComputeAccountDeltas:
  @pytest.mark.parametrize(
    ("old", "new", "deltas"),
    [
      (
        [_debit("1930", "50000"), _credit("2099", "50000")],
        [_debit("1930", "40000"), _debit("1630", "10000"), _credit("2099", "50000")],
        {"1930": -10000, "1630": 10000},
      ),
      (
        [_debit("1930", "30000"), _debit("1630", "20000"), _credit("2099", "50000")],
        [_debit("1930", "50000"), _credit("2099", "50000")],
        {"1930": 20000, "1630": -20000},
      ),
      (
        [_debit("1930", "100.1"), _credit("2099", "100.1")],
        [_debit("1930", "100.3"), _credit("2099", "100.3")],
        {"1930": Decimal("0.2"), "2099": Decimal("-0.2")},
      ),
    ],
    ids=["unchanged accounts are left out", "an account removed entirely", "no float drift"],
  )
  def test_is_what_each_account_changed_by(self, old: list[dict[str, Any]], new: list[dict[str, Any]], deltas: dict[str, Any]) -> None:
    assert compute_account_deltas(old, new) == deltas


class TestCascadedLines:
  def test_keeps_the_lines_as_they_are_and_appends_the_adjustments_by_account(self) -> None:
    lines = cascaded_lines([_stored(_debit("1930", "80000"), "IB 1930", {"1": "STHLM"}), _stored(_credit("2099", "80000"), "IB 2099")], DELTAS)
    assert lines == [
      _debit("1930", "80000", line_description="IB 1930", dimensions={"1": "STHLM"}),
      _credit("2099", "80000", line_description="IB 2099"),
      _debit("1630", "10000", line_description="IB-rättelse 1630"),
      _credit("1930", "10000", line_description="IB-rättelse 1930"),
    ]
    assert sum(line["debit_amount"] for line in lines) == sum(line["credit_amount"] for line in lines)

  def test_credits_a_decrease_and_drops_the_zero_rows(self) -> None:
    existing = [_stored(_debit("1930", "5000")), _stored(_credit("2099", "5000")), _stored(_debit("1510", "0"))]
    assert cascaded_lines(existing, {"1930": Decimal(-8000), "2099": Decimal(8000)}) == [
      _debit("1930", "5000"),
      _credit("2099", "5000"),
      _credit("1930", "8000", line_description="IB-rättelse 1930"),
      _debit("2099", "8000", line_description="IB-rättelse 2099"),
    ]


class Books:
  """A company whose 2019 ingående balans was just corrected, with later years to carry the change into."""

  def __init__(self, session: AsyncSession, company: UUID, user: UUID) -> None:
    self.session, self.company, self.user = session, company, user
    self.log = structlog.get_logger("cascade-test")

  async def year(self, year: int, *, booked: bool = True) -> tuple[str, str | None]:
    """The year and its IB verifikat: 80 000 on 1930 against 2099."""
    period = await insert_fiscal_period(self.session, self.user, self.company, period_start=date(year, 1, 1), period_end=date(year, 12, 31), name=str(year))
    if not booked:
      return str(period), None
    lines = [_debit("1930", "80000"), _credit("2099", "80000")]
    outcome = await set_opening_balances(OperationContext(self.session, self.company, self.user, self.log), {"fiscal_period_id": str(period), "lines": lines})
    assert outcome.ok, outcome
    return str(period), outcome.data["journal_entry_id"]

  async def mark(self, period: str, column: str, value: Any) -> None:
    await self.session.execute(text(f"UPDATE fiscal_periods SET {column} = :v WHERE id = CAST(:p AS uuid)"), {"v": value, "p": period})

  async def cascade(
    self, deltas: Mapping[str, Decimal] = DELTAS, *, lock_date: str | None = None, mode: Literal["storno", "inline"] = "storno"
  ) -> tuple[CascadeResult, list[str]]:
    """What it answers, and the phase of every audited failure."""
    with capture_logs() as logs:
      result = await cascade_opening_balance_correction(
        self.session, self.company, self.user, base_period_start="2019-01-01", deltas=deltas, lock_date=lock_date, mode=mode, log=self.log
      )
    return result, [entry["phase"] for entry in logs if "cascade correction failed" in entry["event"]]

  async def entries(self) -> int:
    return (await self.session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": self.company})).scalar_one()

  async def pointer(self, period: str) -> str:
    found = await self.session.execute(text("SELECT opening_balance_entry_id::text FROM fiscal_periods WHERE id = CAST(:p AS uuid)"), {"p": period})
    return found.scalar_one()

  async def entry(self, entry_id: str) -> dict[str, Any]:
    found = await self.session.execute(
      text("""
        SELECT fiscal_period_id::text AS period, entry_date::text AS day, source_type, voucher_series, description, status
          FROM journal_entries WHERE id = CAST(:e AS uuid)
      """),
      {"e": entry_id},
    )
    return dict(found.mappings().one())

  async def lines(self, entry_id: str) -> set[tuple[str, int, str]]:
    """(account, debit minus credit, text)."""
    found = await self.session.execute(
      text("SELECT account_number, (debit_amount - credit_amount)::int, line_description FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid)"),
      {"e": entry_id},
    )
    return {(account, net, description) for account, net, description in found}


def _skipped(period: str, year: int, reason: str) -> dict[str, Any]:
  return {"fiscal_period_id": period, "period_name": str(year), "reason": reason}


CASCADED = {("1930", 80000, "IB 1930"), ("2099", -80000, "IB 2099"), ("1630", 10000, "IB-rättelse 1630"), ("1930", -10000, "IB-rättelse 1930")}


@pytest_asyncio.fixture
async def books(session: AsyncSession, company: UUID, user: User) -> Books:
  # The base correction added the account it moved the money to.
  await insert_accounts(session, company, user.id, "1630")
  return Books(session, company, user.id)


@pytest.mark.asyncio
class TestCascadeOpeningBalanceCorrection:
  async def test_does_nothing_when_no_account_changed(self, books: Books) -> None:
    period, booked = await books.year(2020)
    assert await books.cascade({}) == ({"corrected": [], "skipped": []}, [])
    assert await books.pointer(period) == booked

  async def test_replaces_an_open_later_year_and_skips_a_closed_one(self, books: Books) -> None:
    period, old = await books.year(2020)
    closed, kept = await books.year(2021)
    await books.mark(closed, "is_closed", value=True)

    result, _ = await books.cascade()

    new = await books.pointer(period)
    assert result == {
      "corrected": [{"fiscal_period_id": period, "period_name": "2020", "journal_entry_id": new, "reversed_entry_id": old}],
      "skipped": [_skipped(closed, 2021, "closed")],
    }
    assert old is not None
    assert new != old
    assert await books.entry(new) == {
      "period": period,
      "day": "2020-01-01",
      "source_type": "opening_balance",
      "voucher_series": "A",
      # BFL 5 kap 5 §: it names the verifikat it corrects.
      "description": "Ingående balanser (korrigerade, rättelse av A1)",
      "status": "posted",
    }
    assert await books.lines(new) == CASCADED
    assert (await books.entry(old))["status"] == "reversed"
    assert await books.pointer(closed) == kept
    # Two ingående balanser, the corrected one and one storno.
    assert await books.entries() == 4

  async def test_skips_a_locked_year_one_behind_the_lock_date_and_one_with_a_bokslut(self, books: Books) -> None:
    locked, _ = await books.year(2020)
    behind, _ = await books.year(2021)
    closing, _ = await books.year(2022)
    await books.mark(locked, "locked_at", datetime.now(UTC))
    await posting_port.post_journal_entry(
      books.session,
      books.company,
      books.user,
      event=dict,
      input_={
        "fiscal_period_id": closing,
        "entry_date": "2022-12-31",
        "description": "Bokslut",
        "source_type": "year_end",
        "lines": [_debit("1930", "1"), _credit("2099", "1")],
      },
    )
    before = await books.entries()
    result, _ = await books.cascade(lock_date="2021-12-31")
    assert result == {"corrected": [], "skipped": [_skipped(locked, 2020, "locked"), _skipped(behind, 2021, "lock_date"), _skipped(closing, 2022, "year_end")]}
    assert await books.entries() == before

  async def test_skips_a_year_whose_bokslut_cannot_be_looked_up(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    period, old = await books.year(2020)
    attempt = cascade.attempt

    async def failing(session: AsyncSession, sql: str, params: dict[str, Any]) -> Any:
      return await (attempt(session, "SELECT 1 / 0", {}) if "'year_end'" in sql else attempt(session, sql, params))

    monkeypatch.setattr(cascade, "attempt", failing)
    assert await books.cascade() == ({"corrected": [], "skipped": [_skipped(period, 2020, "correction_failed")]}, ["year_end_check_failed"])
    assert await books.pointer(period) == old

  async def test_reports_a_year_without_an_ingaende_balans(self, books: Books) -> None:
    period, _ = await books.year(2020, booked=False)
    assert await books.cascade() == ({"corrected": [], "skipped": [_skipped(period, 2020, "no_opening_balance")]}, [])
    assert await books.entries() == 0

  async def test_reports_a_year_that_fails_and_goes_on_with_the_next(self, books: Books) -> None:
    refused, kept = await books.year(2020)
    period, old = await books.year(2021)
    # The last step of the replacement, pointing the year at the new entry, is refused for 2020.
    await books.session.execute(
      text("CREATE FUNCTION refuse_year() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'replacement boom' USING ERRCODE = '42501'; END $$")
    )
    await books.session.execute(
      text(f"""
        CREATE TRIGGER refuse_year BEFORE UPDATE OF opening_balance_entry_id ON fiscal_periods
        FOR EACH ROW WHEN (OLD.id = '{UUID(refused)}') EXECUTE FUNCTION refuse_year()
      """)
    )
    result, phases = await books.cascade()
    new = await books.pointer(period)
    assert result == {
      "corrected": [{"fiscal_period_id": period, "period_name": "2021", "journal_entry_id": new, "reversed_entry_id": old}],
      "skipped": [_skipped(refused, 2020, "correction_failed")],
    }
    assert phases == ["replacement_failed"]
    assert await books.lines(new) == CASCADED
    # Nothing of the refused replacement is left.
    assert kept is not None
    assert (await books.pointer(refused), (await books.entry(kept))["status"]) == (kept, "posted")
    assert await books.entries() == 4

  async def test_inline_adds_the_adjustments_to_the_same_verifikat(self, books: Books) -> None:
    period, entry = await books.year(2020)
    assert entry is not None
    result, _ = await books.cascade(mode="inline")
    assert result == {
      "corrected": [{"fiscal_period_id": period, "period_name": "2020", "journal_entry_id": entry, "reversed_entry_id": None}],
      "skipped": [],
    }
    assert await books.lines(entry) == CASCADED
    assert (await books.pointer(period), await books.entries()) == (entry, 1)
    logged = await books.session.execute(text("SELECT actor FROM journal_entry_rattelse_log WHERE journal_entry_id = CAST(:e AS uuid)"), {"e": entry})
    assert logged.scalars().all() == [books.user]

  async def test_inline_skips_a_year_whose_rattelse_is_refused(self, books: Books) -> None:
    period, entry = await books.year(2020)
    assert entry is not None
    before = await books.lines(entry)
    # A rättelse of an ingående balans takes balance accounts only.
    result = await books.cascade({"3001": Decimal(10000), "1930": Decimal(-10000)}, mode="inline")
    assert result == ({"corrected": [], "skipped": [_skipped(period, 2020, "correction_failed")]}, ["inline_rattelse_failed"])
    assert await books.lines(entry) == before

  async def test_skips_a_year_whose_shifted_lines_are_no_ingaende_balans(self, books: Books) -> None:
    period, entry = await books.year(2020)
    result = await books.cascade({"3001": Decimal(10000), "1930": Decimal(-10000)})
    assert result == ({"corrected": [], "skipped": [_skipped(period, 2020, "validation_failed")]}, [])
    assert (await books.pointer(period), await books.entries()) == (entry, 1)
