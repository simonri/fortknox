"""Port of src/lib/documents/__tests__/underlag-import.test.ts (23 cases).

The TS answered the plan's reads from a double keyed on the query shape. Here the migrated verifikat are real posted
entries carrying source voucher refs, in a closed 2023 and an open 2024 fiscal year. The TS double returned every
voucher whatever fiscal period the read asked for, which is what the "other year" cases rely on to prove the
in-memory year filter; those cases make the read ignore the period the same way (`unfiltered_reads`).
"""

import re
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any

import pytest
import pytest_asyncio
from api.documents import voucher_ref_resolver as resolver
from api.documents.underlag_import import build_underlag_plan, is_period_locked, plan_permits_attach
from api.tests.fixtures.pg import Seeded, insert_balanced_lines, insert_draft_journal_entry, insert_fiscal_period, post
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Ledger:
  """A company with a closed 2023 and an open 2024 fiscal year, and migrated verifikat posted into them."""

  def __init__(self, session: AsyncSession, seeded: Seeded, open_period: str, locked_period: str) -> None:
    self.session = session
    self.seeded = seeded
    self.open = open_period
    self.locked = locked_period
    self._next_number = 47

  async def voucher(
    self,
    *,
    period: str | None = None,
    entry_date: date | None = None,
    source_series: str = "A",
    source_number: int = 31,
    voucher_number: int | None = None,
    description: str = "Inköp kontorsmaterial",
  ) -> str:
    """makeVoucher: a migrated verifikat (our A47 by default) carrying source ref A31, posted in its period."""
    period = period or self.open
    if voucher_number is None:
      voucher_number = self._next_number
      self._next_number += 1
    entry = await insert_draft_journal_entry(
      self.session,
      self.seeded,
      entry_date=entry_date or (date(2024, 3, 14) if period == self.open else date(2023, 3, 14)),
      description=description,
      voucher_series="A",
      voucher_number=voucher_number,
      fiscal_period_id=period,  # type: ignore[arg-type]
    )
    await self.session.execute(
      text("UPDATE journal_entries SET source_voucher_series = :s, source_voucher_number = :n WHERE id = :id"),
      {"s": source_series, "n": source_number, "id": entry},
    )
    await insert_balanced_lines(self.session, entry)
    await post(self.session, entry)
    return str(entry)

  async def close(self, period: str) -> None:
    await self.session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": period})

  async def lock(self, period: str) -> None:
    await self.session.execute(text("UPDATE fiscal_periods SET locked_at = CAST('2025-01-31T00:00:00Z' AS timestamptz) WHERE id = :p"), {"p": period})

  async def plan(self, file_names: list[str], period: str | None = None) -> Any:
    return await build_underlag_plan(self.session, self.seeded.company_id, file_names, period or self.open)

  async def permits(self, file_name: str, journal_entry_id: str, override: bool, period: str | None = None) -> bool:
    return await plan_permits_attach(self.session, self.seeded.company_id, file_name, journal_entry_id, period or self.open, override)


@pytest_asyncio.fixture
async def ledger(session: AsyncSession, seeded: Seeded) -> Ledger:
  open_period = await insert_fiscal_period(
    session, seeded.user_id, seeded.company_id, period_start=date(2024, 1, 1), period_end=date(2024, 12, 31), name="2024"
  )
  locked_period = await insert_fiscal_period(
    session, seeded.user_id, seeded.company_id, period_start=date(2023, 1, 1), period_end=date(2023, 12, 31), name="2023"
  )
  return Ledger(session, seeded, str(open_period), str(locked_period))


@pytest.fixture
def unfiltered_reads(monkeypatch: pytest.MonkeyPatch) -> None:
  """The TS double: the number-filtered read answers every voucher, whatever fiscal period it asked for."""
  read: Callable[..., Awaitable[Any]] = resolver.fetch_vouchers_for_numbers

  async def every_period(session: AsyncSession, company_id: Any, numbers: Any, fiscal_period_id: str | None = None) -> Any:
    return await read(session, company_id, numbers, None)

  monkeypatch.setattr(resolver, "fetch_vouchers_for_numbers", every_period)


class TestBuildUnderlagPlan:
  async def test_matches_a_filename_prefix_to_the_migrated_verifikat_it_names(self, ledger: Ledger) -> None:
    je = await ledger.voucher()
    plan = await ledger.plan(["A31_8c2db060-79ba-4b6e-9f3d-4b0042aa5c52.pdf"])
    row = plan.rows[0]
    assert (row["file_name"], row["status"], row["parsed_ref"], row["journal_entry_id"]) == (
      "A31_8c2db060-79ba-4b6e-9f3d-4b0042aa5c52.pdf",
      "matched",
      {"series": "A", "number": 31},
      je,
    )
    candidate = row["candidates"][0]
    assert (candidate["voucher_label"], candidate["source_voucher_label"], candidate["period_locked"]) == ("A47", "A31", False)
    assert (plan.summary.total, plan.summary.matched) == (1, 1)

  async def test_matches_on_the_source_number_not_our_renumbered_one(self, ledger: Ledger) -> None:
    # The import renumbered source A31 to A47: a file named after our own number must NOT match.
    await ledger.voucher()
    plan = await ledger.plan(["A47_kvitto.pdf"])
    assert plan.rows[0]["status"] == "no_match"

  async def test_reports_a_locked_period_instead_of_proposing_a_link_the_db_will_refuse(self, ledger: Ledger) -> None:
    je = await ledger.voucher(period=ledger.locked)
    await ledger.close(ledger.locked)
    plan = await ledger.plan(["A31.pdf"], ledger.locked)
    assert (plan.rows[0]["status"], plan.rows[0]["journal_entry_id"]) == ("period_locked", je)
    assert plan.rows[0]["candidates"][0]["period_locked"] is True
    assert plan.summary.period_locked == 1

  async def test_treats_a_period_with_locked_at_set_as_locked_even_when_not_closed(self, ledger: Ledger) -> None:
    await ledger.voucher()
    await ledger.lock(ledger.open)
    plan = await ledger.plan(["A31.pdf"])
    assert plan.rows[0]["status"] == "period_locked"

  async def test_resolves_only_inside_the_declared_year_when_a_ref_exists_in_several(self, ledger: Ledger, unfiltered_reads: None) -> None:
    await ledger.voucher(period=ledger.locked, entry_date=date(2023, 3, 14))
    je_2024 = await ledger.voucher()
    await ledger.close(ledger.locked)
    plan = await ledger.plan(["A31.pdf"])
    assert plan.rows[0]["status"] == "matched"
    assert plan.rows[0]["journal_entry_id"] == je_2024
    # The other year's A31 is not even offered as a candidate.
    assert [c["journal_entry_id"] for c in plan.rows[0]["candidates"]] == [je_2024]

  async def test_never_proposes_a_verifikat_outside_the_declared_year_even_as_the_only_one(self, ledger: Ledger, unfiltered_reads: None) -> None:
    await ledger.voucher(period=ledger.locked)
    await ledger.close(ledger.locked)
    plan = await ledger.plan(["A31.pdf"])
    assert plan.rows[0]["status"] == "no_match"
    assert plan.rows[0]["journal_entry_id"] is None
    assert plan.rows[0]["candidates"] == []

  async def test_still_hands_back_a_choice_when_one_ref_repeats_inside_the_declared_year(self, ledger: Ledger) -> None:
    je_a = await ledger.voucher()
    je_b = await ledger.voucher(entry_date=date(2024, 9, 2))
    plan = await ledger.plan(["A31.pdf"])
    assert plan.rows[0]["status"] == "ambiguous"
    assert plan.rows[0]["journal_entry_id"] is None
    # The read is ordered by id, as the TS's paged read was.
    assert [c["journal_entry_id"] for c in plan.rows[0]["candidates"]] == sorted([je_a, je_b])
    assert plan.summary.ambiguous == 1

  async def test_reports_which_year_the_plan_was_resolved_against(self, ledger: Ledger) -> None:
    await ledger.voucher()
    assert (await ledger.plan(["A31.pdf"])).fiscal_period_id == ledger.open

  async def test_never_auto_selects_a_collision_list_ref_even_on_a_clean_single_hit(self, ledger: Ledger) -> None:
    # "A4.pdf" is a scanner's paper size far more often than verifikat A4.
    je = await ledger.voucher(source_number=4, voucher_number=4)
    row = (await ledger.plan(["A4 scan.pdf"])).rows[0]
    assert (row["status"], row["parsed_ref"], row["journal_entry_id"]) == ("needs_confirmation", {"series": "A", "number": 4}, je)

  async def test_never_auto_selects_a_series_less_filename_even_on_a_single_hit(self, ledger: Ledger) -> None:
    je = await ledger.voucher()
    plan = await ledger.plan(["31.pdf"])
    row = plan.rows[0]
    assert (row["status"], row["parsed_ref"], row["journal_entry_id"]) == ("needs_confirmation", {"series": None, "number": 31}, je)
    assert plan.summary.needs_confirmation == 1

  async def test_reports_an_unreadable_filename_as_unparsed_without_touching_the_ledger(self, ledger: Ledger) -> None:
    await ledger.voucher()
    plan = await ledger.plan(["kvitto ica.pdf"])
    assert plan.rows[0] == {"file_name": "kvitto ica.pdf", "status": "unparsed", "parsed_ref": None, "journal_entry_id": None, "candidates": []}
    assert plan.summary.unparsed == 1

  async def test_flags_a_ledger_with_no_source_refs_at_all_so_the_miss_is_explained(self, ledger: Ledger) -> None:
    plan = await ledger.plan(["A31.pdf"])
    assert plan.rows[0]["status"] == "no_match"
    assert plan.no_source_refs is True

  async def test_does_not_blame_missing_source_refs_when_the_ledger_has_them(self, ledger: Ledger) -> None:
    await ledger.voucher(source_number=120)
    plan = await ledger.plan(["A31.pdf"])
    assert plan.rows[0]["status"] == "no_match"
    assert plan.no_source_refs is False

  async def test_skips_the_diagnostic_round_trip_once_anything_matched(self, ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    await ledger.voucher()
    counted: list[str] = []

    async def no_refs(session: AsyncSession, company_id: Any, fiscal_period_id: str) -> bool:
      counted.append(fiscal_period_id)
      return False

    monkeypatch.setattr(resolver, "has_source_ref_vouchers", no_refs)
    plan = await ledger.plan(["A31.pdf", "kvitto.pdf"])
    assert plan.no_source_refs is False
    assert counted == []

  async def test_counts_a_mixed_batch_correctly(self, ledger: Ledger) -> None:
    await ledger.voucher()
    plan = await ledger.plan(["A31_a.pdf", "A31_b.pdf", "A99.pdf", "kvitto.pdf"])
    assert plan.summary.to_dict() == {
      "total": 4,
      "matched": 2,
      "needs_confirmation": 0,
      "ambiguous": 0,
      "period_locked": 0,
      "no_match": 1,
      "unparsed": 1,
    }


class TestPlanPermitsAttach:
  async def test_override_permits_an_unresolvable_filename_onto_any_same_year_target(self, ledger: Ledger) -> None:
    assert await ledger.permits("kvitto ica.pdf", "je-1", True) is True
    # A parsed ref with no candidate in the year is unresolvable too.
    assert await ledger.permits("A99.pdf", "je-1", True) is True

  async def test_override_does_not_permit_a_resolvable_filename_onto_a_different_target(self, ledger: Ledger) -> None:
    je = await ledger.voucher()
    assert await ledger.permits("A31.pdf", "je-other", True) is False
    assert await ledger.permits("A31.pdf", je, True) is True

  async def test_accepts_the_entry_the_filename_resolves_to(self, ledger: Ledger) -> None:
    je = await ledger.voucher()
    assert await ledger.permits("A31.pdf", je, False) is True

  async def test_accepts_any_candidate_of_an_ambiguous_filename_the_user_picked_one(self, ledger: Ledger) -> None:
    await ledger.voucher()
    je_b = await ledger.voucher()
    assert await ledger.permits("A31.pdf", je_b, False) is True

  async def test_refuses_a_target_in_another_fiscal_year_even_when_the_ref_matches(self, ledger: Ledger, unfiltered_reads: None) -> None:
    other_year = await ledger.voucher(period=ledger.locked)
    await ledger.close(ledger.locked)
    assert await ledger.permits("A31.pdf", other_year, False) is False

  async def test_refuses_an_entry_the_filename_does_not_point_at(self, ledger: Ledger) -> None:
    await ledger.voucher()
    assert await ledger.permits("A31.pdf", "je-other", False) is False

  async def test_refuses_an_unreadable_filename_outright(self, ledger: Ledger) -> None:
    je = await ledger.voucher()
    assert await ledger.permits("kvitto.pdf", je, False) is False


class TestIsPeriodLocked:
  async def test_mirrors_enforce_period_lock_documents(self, session: AsyncSession) -> None:
    # The TS read the latest migration's definition; here it is the function the database runs.
    definition = (await session.execute(text("SELECT pg_get_functiondef(CAST('public.enforce_period_lock_documents' AS regproc))"))).scalar_one()
    assert re.search(r"JOIN public\.fiscal_periods fp ON fp\.id = je\.fiscal_period_id", definition)
    assert re.search(r"IF v_is_closed OR v_locked_at IS NOT NULL THEN", definition)

    assert is_period_locked({"is_closed": False, "locked_at": None}) is False
    assert is_period_locked({"is_closed": True, "locked_at": None}) is True
    assert is_period_locked({"is_closed": False, "locked_at": "2026-09-26T08:33:14Z"}) is True
    # An entry without a period: the trigger's lookup finds no row and lets the link through.
    assert is_period_locked(None) is False
