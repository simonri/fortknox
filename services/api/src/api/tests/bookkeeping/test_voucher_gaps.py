"""Port of src/lib/core/bookkeeping/__tests__/voucher-gaps.test.ts (17 cases): voucher number gaps (BFNAR 2013:2
p. 5.9: every series unbroken and checkable; a gap needs a documented reason). One listing behind every door; a failed
read is an error, never "no gaps".

The TS queued its supabase answers; here the listing reads real sequences, verifikat and explanations, and the gaps
are detect_voucher_gaps' own. A failed read is a statement the database refuses.
"""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import journal_rpc, voucher_gaps
from api.bookkeeping.voucher_gaps import (
  VoucherGapCheckError,
  check_voucher_gap_explanation,
  list_voucher_gaps,
  save_voucher_gap_explanation,
  voucher_gap_explanation_from_params,
)
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_fiscal_period, insert_posted_journal_entry, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest_asyncio.fixture
async def s(session: AsyncSession) -> Seeded:
  return await seed_company(session)


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """The SQL the module runs itself (detect_voucher_gaps is journal_rpc's)."""
  seen: list[str] = []

  def record(sql: str) -> Any:
    seen.append(sql)
    return text(sql)

  monkeypatch.setattr(voucher_gaps, "text", record)
  return seen


def failing_read(monkeypatch: pytest.MonkeyPatch, marker: str) -> None:
  monkeypatch.setattr(voucher_gaps, "text", lambda sql: text("SELECT 1 / 0") if marker in sql else text(sql))


async def sequence(session: AsyncSession, s: Seeded, series: str, last_number: int) -> None:
  await session.execute(
    text("""
      INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number) VALUES (:c, :u, :fp, :s, :n)
      ON CONFLICT (company_id, fiscal_period_id, voucher_series) DO UPDATE SET last_number = EXCLUDED.last_number
    """),
    {"c": s.company_id, "u": s.user_id, "fp": s.fiscal_period_id, "s": series, "n": last_number},
  )


async def vouchers(session: AsyncSession, s: Seeded, series: str, numbers: list[int]) -> None:
  for number in numbers:
    await insert_posted_journal_entry(session, s, voucher_series=series, voucher_number=number)
  await sequence(session, s, series, max(numbers))


async def explain(session: AsyncSession, s: Seeded, gap_start: int, gap_end: int, explanation: str) -> dict[str, Any]:
  """A documented gap in series A, as the listing shows it."""
  explanation_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO voucher_gap_explanations (id, company_id, user_id, fiscal_period_id, voucher_series, gap_start, gap_end, explanation, created_at)
      VALUES (:id, :c, :u, :fp, 'A', :gs, :ge, :ex, :at)
    """),
    {
      "id": explanation_id,
      "c": s.company_id,
      "u": s.user_id,
      "fp": s.fiscal_period_id,
      "gs": gap_start,
      "ge": gap_end,
      "ex": explanation,
      "at": datetime(2026, 5, 20, tzinfo=UTC),
    },
  )
  return {"id": str(explanation_id), "explanation": explanation, "user_id": str(s.user_id), "created_at": "2026-05-20T00:00:00+00:00"}


async def cancel(session: AsyncSession, entry_id: UUID) -> None:
  """cancel_orphaned_entry's end state, written past the triggers."""
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id"), {"id": entry_id})
  await session.execute(text("SET LOCAL session_replication_role = origin"))


@pytest.mark.asyncio
class TestListVoucherGaps:
  async def test_checks_every_series_the_year_has_a_sequence_for_and_joins_the_explanations(self, session: AsyncSession, s: Seeded) -> None:
    await vouchers(session, s, "A", [1, 2, 4])
    await vouchers(session, s, "B", [1, 2, 3, 4, 5, 6, 10])
    explanation = await explain(session, s, 3, 3, "Avbruten bokning")
    # Neither another company's nor another year's explanation of the same numbers is this gap's.
    await explain(session, await seed_company(session), 3, 3, "Annat bolag")
    last_year = await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
    await explain(session, Seeded(s.user_id, s.company_id, last_year), 3, 3, "Förra året")

    listing = await list_voucher_gaps(session, s.company_id, str(s.fiscal_period_id))

    assert sorted(listing.series) == ["A", "B"]
    assert sorted(listing.sequence_series) == ["A", "B"]
    assert sorted(listing.gaps, key=lambda g: g["series"]) == [
      {"series": "A", "gap_start": 3, "gap_end": 3, "explanation": explanation},
      {"series": "B", "gap_start": 7, "gap_end": 9, "explanation": None},
    ]

  async def test_checks_series_a_when_the_year_has_no_sequence_row(self, session: AsyncSession, s: Seeded, reads: list[str]) -> None:
    listing = await list_voucher_gaps(session, s.company_id, str(s.fiscal_period_id))
    assert (listing.series, listing.sequence_series, listing.gaps) == (["A"], [], [])
    # No gaps: the explanations are not read.
    assert not any("voucher_gap_explanations" in sql for sql in reads)

    # Series A really is checked, not reported as unbroken unread.
    await insert_posted_journal_entry(session, s, voucher_number=2)
    await session.execute(text("DELETE FROM voucher_sequences WHERE company_id = :c"), {"c": s.company_id})
    listing = await list_voucher_gaps(session, s.company_id, str(s.fiscal_period_id))
    assert listing.gaps == [{"series": "A", "gap_start": 1, "gap_end": 1, "explanation": None}]

  async def test_checks_only_the_filtered_series_without_reading_the_sequences(self, session: AsyncSession, s: Seeded, reads: list[str]) -> None:
    await vouchers(session, s, "A", [2])
    listing = await list_voucher_gaps(session, s.company_id, str(s.fiscal_period_id), series="F")
    assert (listing.series, listing.gaps) == (["F"], [])
    assert not any("voucher_sequences" in sql for sql in reads)

  @pytest.mark.parametrize("stage", ["voucher_sequences", "detect_voucher_gaps", "voucher_gap_explanations"])
  async def test_throws_when_a_read_fails(self, session: AsyncSession, s: Seeded, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    await vouchers(session, s, "A", [1, 2, 4])
    if stage == "detect_voucher_gaps":

      async def refused(*_args: Any) -> Any:
        raise journal_rpc.RpcError("timeout", "57014")

      monkeypatch.setattr(journal_rpc, "detect_voucher_gaps", refused)
    else:
      failing_read(monkeypatch, f"FROM {stage}")

    with pytest.raises(VoucherGapCheckError) as e:
      await list_voucher_gaps(session, s.company_id, str(s.fiscal_period_id))
    assert e.value.stage == stage


class Series:
  """A97, A98 cancelled, A99 missing (explained), A100: the series an auditor reads as A97, A100. A98 is no gap
  (detect_voucher_gaps counts it as used), so it is listed apart, or it is accounted for nowhere. The TS stubbed the
  detection to A99 only; the real one also reports the numbers before A97."""

  def __init__(self, s: Seeded) -> None:
    self.s = s
    self.cancelled = UUID(int=0)
    self.gap_note: dict[str, Any] = {}
    self.cancelled_note: dict[str, Any] = {}


LEADING_GAP = {"series": "A", "gap_start": 1, "gap_end": 96, "explanation": None}


@pytest_asyncio.fixture
async def series(session: AsyncSession, s: Seeded) -> Series:
  out = Series(s)
  await insert_posted_journal_entry(session, s, voucher_number=97, entry_date=date(2026, 5, 11), description="Hyra maj")
  out.cancelled = await insert_posted_journal_entry(
    session, s, voucher_number=98, entry_date=date(2026, 5, 12), description="Betalning leverantörsfaktura 1043"
  )
  await cancel(session, out.cancelled)
  await insert_posted_journal_entry(session, s, voucher_number=100, entry_date=date(2026, 5, 14), description="Kundbetalning")
  await insert_draft_journal_entry(session, s, entry_date=date(2026, 5, 15), description="Utkast")
  await cancel(session, await insert_draft_journal_entry(session, s, entry_date=date(2026, 5, 15), description="Makulerat utkast"))
  await sequence(session, s, "A", 100)

  last_year = await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
  await cancel(
    session,
    await insert_posted_journal_entry(session, s, voucher_number=40, entry_date=date(2025, 5, 12), description="Förra året", fiscal_period_id=last_year),
  )
  other = await seed_company(session)
  await cancel(session, await insert_posted_journal_entry(session, other, voucher_number=5, entry_date=date(2026, 5, 12), description="Annat bolag"))

  out.gap_note = await explain(session, s, 99, 99, "Avbruten bokning")
  out.cancelled_note = await explain(session, s, 98, 98, "Betalningen kunde inte kopplas")
  return out


@pytest.mark.asyncio
class TestListVoucherGapsWithCancelled:
  async def test_lists_a_cancelled_numbered_verifikat_as_its_own_kind_apart_from_the_gaps(
    self, session: AsyncSession, series: Series, reads: list[str]
  ) -> None:
    listing = await list_voucher_gaps(session, series.s.company_id, str(series.s.fiscal_period_id), with_cancelled=True)

    assert listing.gaps == [LEADING_GAP, {"series": "A", "gap_start": 99, "gap_end": 99, "explanation": series.gap_note}]
    assert listing.cancelled == [
      {
        "id": str(series.cancelled),
        "series": "A",
        "voucher_number": 98,
        "entry_date": "2026-05-12",
        "description": "Betalning leverantörsfaktura 1043",
        "explanation": series.cancelled_note,
      }
    ]
    # One explanation read serves the gaps and the cancelled numbers.
    assert sum("FROM voucher_gap_explanations" in sql for sql in reads) == 1

  async def test_never_lists_a_draft_or_a_cancelled_draft_neither_holds_a_number(self, session: AsyncSession, series: Series) -> None:
    s = series.s
    # Nor a cancelled number of a series that was not checked.
    await cancel(session, await insert_posted_journal_entry(session, s, voucher_series="K", voucher_number=1))
    await session.execute(text("DELETE FROM voucher_sequences WHERE company_id = :c AND voucher_series = 'K'"), {"c": s.company_id})

    listing = await list_voucher_gaps(session, s.company_id, str(s.fiscal_period_id), with_cancelled=True)

    assert listing.cancelled is not None
    assert [c["id"] for c in listing.cancelled] == [str(series.cancelled)]

  async def test_reads_the_explanations_for_a_cancelled_number_even_when_the_year_has_no_gap(self, session: AsyncSession, s: Seeded) -> None:
    await vouchers(session, s, "A", [1, 2])
    await cancel(session, await insert_posted_journal_entry(session, s, voucher_number=3))
    note = await explain(session, s, 3, 3, "Betalningen kunde inte kopplas")

    listing = await list_voucher_gaps(session, s.company_id, str(s.fiscal_period_id), with_cancelled=True)

    assert listing.gaps == []
    assert listing.cancelled is not None
    assert [(c["voucher_number"], c["explanation"]) for c in listing.cancelled] == [(3, note)]

  async def test_does_not_read_cancelled_verifikat_without_with_cancelled(self, session: AsyncSession, series: Series, reads: list[str]) -> None:
    """The year-end gate needs only the gaps."""
    listing = await list_voucher_gaps(session, series.s.company_id, str(series.s.fiscal_period_id))
    assert listing.cancelled is None
    assert not any("FROM journal_entries" in sql for sql in reads)

  async def test_throws_when_the_cancelled_read_fails_never_none_cancelled(self, session: AsyncSession, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    failing_read(monkeypatch, "status = 'cancelled'")
    with pytest.raises(VoucherGapCheckError) as e:
      await list_voucher_gaps(session, s.company_id, str(s.fiscal_period_id), with_cancelled=True)
    assert e.value.stage == "cancelled_vouchers"


def gap(s: Seeded) -> dict[str, Any]:
  return {
    "fiscal_period_id": str(s.fiscal_period_id),
    "voucher_series": "A",
    "gap_start": 5,
    "gap_end": 7,
    "explanation": "  Avbruten bokning vid bankimport  ",
  }


async def explanation_count(session: AsyncSession, s: Seeded) -> int:
  return await scalar(session, "SELECT count(*) FROM voucher_gap_explanations WHERE company_id = :c", c=s.company_id)


@pytest.mark.asyncio
class TestSaveVoucherGapExplanation:
  async def test_inserts_the_trimmed_explanation_for_the_companys_year(self, session: AsyncSession, s: Seeded) -> None:
    result = await save_voucher_gap_explanation(session, s.company_id, s.user_id, gap(s))

    row = (await session.execute(text("SELECT * FROM voucher_gap_explanations WHERE company_id = :c"), {"c": s.company_id})).mappings().one()
    assert result["ok"] is True
    assert datetime.fromisoformat(result["data"].pop("created_at")) == row["created_at"]
    assert result["data"] == {**gap(s), "id": str(row["id"]), "explanation": "Avbruten bokning vid bankimport"}
    assert (row["user_id"], row["fiscal_period_id"]) == (s.user_id, s.fiscal_period_id)
    assert (row["voucher_series"], row["gap_start"], row["gap_end"]) == ("A", 5, 7)
    assert row["explanation"] == "Avbruten bokning vid bankimport"

  @pytest.mark.parametrize(
    "patch",
    [
      pytest.param({"voucher_series": "a"}, id="a series outside A-Z"),
      pytest.param({"voucher_series": "AB"}, id="a two-letter series"),
      pytest.param({"gap_start": 9, "gap_end": 7}, id="gap_end before gap_start"),
      pytest.param({"gap_start": 0}, id="a zero gap_start"),
      pytest.param({"explanation": "   "}, id="a blank explanation"),
      pytest.param({"explanation": "x" * 501}, id="an explanation over 500 characters (the table CHECK)"),
      pytest.param({"fiscal_period_id": "fp-1"}, id="a fiscal_period_id that is not a UUID"),
    ],
  )
  async def test_400_validation_error_before_any_read(self, session: AsyncSession, s: Seeded, reads: list[str], patch: dict[str, Any]) -> None:
    result = await save_voucher_gap_explanation(session, s.company_id, s.user_id, {**gap(s), **patch})
    assert (result["ok"], result["code"], result["status"]) == (False, "VALIDATION_ERROR", 400)
    assert reads == []

  async def test_measures_the_explanation_in_code_points(self, session: AsyncSession, s: Seeded) -> None:
    # An emoji is two UTF-16 units; zod 4.6 and the table's CHECK count it as one.
    over = await save_voucher_gap_explanation(session, s.company_id, s.user_id, {**gap(s), "explanation": "😀" * 501})
    assert (over["ok"], over["code"]) == (False, "VALIDATION_ERROR")
    result = await save_voucher_gap_explanation(session, s.company_id, s.user_id, {**gap(s), "explanation": "😀" * 500})
    assert result["ok"] is True

  async def test_404_for_another_companys_year(self, session: AsyncSession, s: Seeded) -> None:
    other = await seed_company(session)
    result = await save_voucher_gap_explanation(session, s.company_id, s.user_id, gap(other))
    assert (result["ok"], result["code"], result["status"]) == (False, "NOT_FOUND", 404)
    assert await explanation_count(session, s) == 0

  async def test_409_for_a_gap_that_already_has_one(self, session: AsyncSession, s: Seeded) -> None:
    first = await explain(session, s, 5, 7, "Den första")
    result = await save_voucher_gap_explanation(session, s.company_id, s.user_id, gap(s))
    assert (result["ok"], result["code"], result["status"]) == (False, "VOUCHER_GAP_ALREADY_EXPLAINED", 409)
    # Write-once: the first explanation stands (it used to upsert in the app).
    stored = await scalar(session, "SELECT explanation FROM voucher_gap_explanations WHERE id = :id", id=first["id"])
    assert stored == "Den första"

  async def test_403_forbidden_when_the_write_policy_refuses_the_session(self, session: AsyncSession, s: Seeded) -> None:
    result = await save_voucher_gap_explanation(session, s.company_id, s.user_id, gap(s), write_allowed=False)
    assert (result["ok"], result["code"], result["status"]) == (False, "FORBIDDEN", 403)
    assert await explanation_count(session, s) == 0


@pytest.mark.asyncio
class TestCheckVoucherGapExplanation:
  """The same verdict, nothing written."""

  async def test_previews_the_trimmed_explanation(self, session: AsyncSession, s: Seeded) -> None:
    result = await check_voucher_gap_explanation(session, s.company_id, gap(s))
    assert result == {"ok": True, "preview": {**gap(s), "explanation": "Avbruten bokning vid bankimport"}}
    assert await explanation_count(session, s) == 0

  async def test_409_for_an_explained_gap(self, session: AsyncSession, s: Seeded) -> None:
    await explain(session, s, 5, 7, "Den första")
    result = await check_voucher_gap_explanation(session, s.company_id, gap(s))
    assert (result["ok"], result["code"], result["status"]) == (False, "VOUCHER_GAP_ALREADY_EXPLAINED", 409)


class TestVoucherGapExplanationFromParams:
  def test_reads_a_numeric_string_range_as_numbers(self) -> None:
    params = {"fiscal_period_id": "fp", "voucher_series": "A", "gap_start": 5, "gap_end": 7, "explanation": "Avbruten"}
    assert voucher_gap_explanation_from_params({**params, "gap_start": "5", "gap_end": "7", "extra": True}) == params

  def test_trims_a_numeric_string_as_js_does(self) -> None:
    result = voucher_gap_explanation_from_params({"gap_start": "\ufeff5", "gap_end": "7\x1f"})
    assert (result["gap_start"], result["gap_end"]) == (5, "7\x1f")

  def test_leaves_a_number_past_the_digit_limit_for_the_schema_to_refuse(self) -> None:
    digits = "9" * 5000
    assert voucher_gap_explanation_from_params({"gap_start": digits, "gap_end": digits})["gap_start"] == digits
