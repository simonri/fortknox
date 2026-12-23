"""Port of src/lib/core/bookkeeping/__tests__/previous-fiscal-period.test.ts (5 cases, the it.each being 5 rows of one)
against api.bookkeeping.period_service; resolve_previous_fiscal_period on real rows."""

from collections.abc import Callable
from typing import Any

import pytest
from api.bookkeeping.period_service import PeriodServiceError, pick_previous_fiscal_period, resolve_previous_fiscal_period
from api.tests.bookkeeping.test_period_service import company, period, refuse
from api.tests.fixtures.pg import Seeded
from sqlalchemy.ext.asyncio import AsyncSession

type P = dict[str, Any]


def year(y: int) -> P:
  return {"id": str(y), "period_start": f"{y}-01-01", "period_end": f"{y}-12-31"}


Y2023, Y2024 = year(2023), year(2024)
CURRENT = {"period_start": "2025-01-01"}


def _by_id(link: str | None, periods: list[P]) -> P | None:
  return next((p for p in periods if link and p["id"] == link), None)


def _latest(_link: str | None, periods: list[P]) -> P | None:
  return max((p for p in periods if p["period_end"] < CURRENT["period_start"]), key=lambda p: p["period_end"], default=None)


def _tax_depreciation(link: str | None, periods: list[P]) -> P | None:
  if link:
    linked = _by_id(link, periods)
    return linked if linked is not None and linked["period_end"] == "2024-12-31" else None
  return next((p for p in periods if p["period_end"] == "2024-12-31"), None)


# The four rules "the previous year" was resolved by, as they stood.
OLD: dict[str, Callable[[str | None, list[P]], P | None]] = {
  # resultatrapport: the link, else the latest period ending before.
  "link_else_latest": lambda link, periods: _by_id(link, periods) or _latest(link, periods),
  # SIE export: the latest period ending before, link ignored.
  "latest": _latest,
  # annual report, iXBRL, continuity check: the link only.
  "link_only": _by_id,
  # tax depreciation: the link if adjacent (else none), without a link the adjacent one.
  "tax_depreciation": _tax_depreciation,
}


class TestPickPreviousFiscalPeriod:
  """Parity with the four rules it replaced: in the common case (a linked, adjacent chain) every old rule and the new one
  agree. The table records where they disagreed, and what the one rule now answers: the year ending the day before, or
  none. `old` is in OLD's order."""

  @pytest.mark.parametrize(
    ("link", "periods", "expected", "old"),
    [
      pytest.param("2024", [Y2023, Y2024], Y2024, [Y2024, Y2024, Y2024, Y2024], id="linked and adjacent"),
      pytest.param(None, [Y2023, Y2024], Y2024, [Y2024, Y2024, None, Y2024], id="adjacent, never linked (old multi-year SIE imports)"),
      pytest.param(None, [Y2023], None, [Y2023, Y2023, None, None], id="a gap: 2024 missing, 2023 present, no link"),
      pytest.param("2023", [Y2023, Y2024], Y2024, [Y2023, Y2024, Y2023, None], id="a link across the gap to 2023, 2024 present"),
      pytest.param("2023", [Y2023], None, [Y2023, Y2023, Y2023, None], id="a link across the gap to 2023, 2024 missing"),
    ],
  )
  def test_answers_the_year_ending_the_day_before(self, link: str | None, periods: list[P], expected: P | None, old: list[P | None]) -> None:
    assert [rule(link, periods) for rule in OLD.values()] == old
    assert pick_previous_fiscal_period({**CURRENT, "previous_period_id": link}, periods) == expected


@pytest.mark.asyncio
class TestResolvePreviousFiscalPeriod:
  async def resolve(self, session: AsyncSession, s: Seeded, link: Any = None) -> Any:
    found = await resolve_previous_fiscal_period(session, s.company_id, {**CURRENT, "previous_period_id": str(link) if link else None})
    return found and found["id"]

  async def test_takes_the_linked_period_when_it_ends_the_day_before(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    assert await self.resolve(session, s, s.fiscal_period_id) == str(s.fiscal_period_id)

  async def test_falls_back_to_the_period_ending_the_day_before_when_the_link_is_not_adjacent(self, session: AsyncSession) -> None:
    s = await company(session, "2023-01-01", "2023-12-31")
    adjacent = await period(session, s, "2024-01-01", "2024-12-31")
    assert await self.resolve(session, s, s.fiscal_period_id) == str(adjacent)

  async def test_answers_null_when_no_period_ends_the_day_before(self, session: AsyncSession) -> None:
    s = await company(session, "2023-01-01", "2023-12-31")
    # Another company's year does.
    await company(session, "2024-01-01", "2024-12-31")
    assert await self.resolve(session, s) is None

  async def test_throws_on_a_failed_read(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    refuse(monkeypatch, session, "FROM fiscal_periods", "timeout")
    with pytest.raises(PeriodServiceError, match="^Failed to read the previous fiscal year: timeout$"):
      await self.resolve(session, s)
