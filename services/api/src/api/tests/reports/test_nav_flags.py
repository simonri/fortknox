"""Port of src/lib/dashboard/__tests__/nav-flags.test.ts over real rows. Its three deploy-time fallbacks for a missing RPC have
nothing to fall back from here: the RPC is ported code, and what it counts is tested in
tests/integrity/test_pg_dashboard_nav_flags_rpc.py."""

from unittest.mock import AsyncMock

import pytest
from api.common import dashboard_nav_flags
from api.common.dashboard_nav_flags import DashboardNavFlagsRow
from api.reports.nav_flags import get_dashboard_nav_flags
from api.tests.reports.conftest import Books
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

pytestmark = pytest.mark.asyncio

_FLAGS = ("hasWebshop", "hasMileageTrips", "hasExpenseClaims", "hasPosSales")


async def shown(books: Books) -> list[str]:
  flags = await get_dashboard_nav_flags(books.session, books.company_id)
  assert tuple(flags) == _FLAGS
  return [name for name, value in flags.items() if value]


async def expense_claim(books: Books) -> None:
  await books.insert("expense_claims", claimant_name="Eva", description="Tåg", expense_date="2026-05-01", amount_sek=100, expense_account="5810")


async def pos_connection(books: Books, **columns: str) -> None:
  venue = {"provider": "zettle", "provider_name": "Zettle", "venue_ref": "v1", "venue_name": "Butiken", "sync_from": "2026-05-01"}
  await books.insert("pos_connections", **venue, **columns)


class TestDashboardNavFlags:
  async def test_nothing_shows_for_a_company_without_rows(self, books: Books) -> None:
    assert await shown(books) == []

  @pytest.mark.parametrize(("row", "expected"), [((True, False), ["hasWebshop"]), ((False, True), ["hasMileageTrips"])])
  async def test_reads_the_webshop_and_the_trips_from_the_rpc(
    self, books: Books, monkeypatch: pytest.MonkeyPatch, row: tuple[bool, bool], expected: list[str]
  ) -> None:
    read = AsyncMock(return_value=DashboardNavFlagsRow(*row))
    monkeypatch.setattr(dashboard_nav_flags, "get_dashboard_nav_flags", read)
    assert await shown(books) == expected
    read.assert_awaited_once_with(books.session, books.company_id)

  async def test_shows_utlagg_once_a_claim_exists(self, books: Books) -> None:
    await expense_claim(books)
    assert await shown(books) == ["hasExpenseClaims"]

  async def test_shows_kassarapporter_once_a_pos_connection_exists(self, books: Books) -> None:
    """An ended one too: its fetched days stay reachable."""
    await pos_connection(books, status="disconnected", ended_at="2026-06-01T00:00:00Z")
    assert await shown(books) == ["hasPosSales"]

  async def test_another_companys_rows_do_not_count(self, books: Books) -> None:
    await expense_claim(books)
    await pos_connection(books, status="needs_setup")
    books.company_id = await books.session.scalar(text("SELECT gen_random_uuid()"))
    assert await shown(books) == []

  async def test_a_failed_read_hides_its_rows_and_leaves_the_session_usable(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await expense_claim(books)
    monkeypatch.setattr(dashboard_nav_flags, "get_dashboard_nav_flags", AsyncMock(side_effect=OperationalError("SELECT", {}, Exception("timeout"))))
    await books.session.execute(text("ALTER TABLE pos_connections RENAME TO pos_connections_gone"))
    assert await shown(books) == ["hasExpenseClaims"]
