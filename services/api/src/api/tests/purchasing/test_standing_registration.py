"""Port of src/lib/supplier-invoices/__tests__/standing-registration.test.ts (7): the registration verifikat booked from a
supplier invoice that still stands. The verifikat are rows; a failed read is a table that is not there.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.correction_chain import LiveEntry
from api.models.user import User
from api.supplier_invoices import standing_registration
from api.supplier_invoices.standing_registration import find_standing_registration
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import replica
from api.tests.purchasing.si_fakes import insert_si
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, invoice: str) -> None:
    self.session, self.company, self.user, self.invoice = session, company, user, invoice

  async def entry(self, **columns: Any) -> str:
    entry = str(await posted_entry(self.session, self.company, self.user))
    async with replica(self.session):
      for column, value in columns.items():
        cast = "uuid" if column in ("source_id", "correction_of_id") else "text"
        cast = "timestamptz" if column == "committed_at" else cast
        await self.session.execute(
          text(f"UPDATE journal_entries SET {column} = CAST(CAST(:v AS text) AS {cast}) WHERE id = CAST(:id AS uuid)"), {"v": value, "id": entry}
        )
    return entry

  async def registration(self, status: str = "posted", **columns: Any) -> str:
    return await self.entry(**{"source_type": "supplier_invoice_registered", "source_id": self.invoice, "status": status, **columns})

  async def correction(self, of: str, status: str = "posted") -> str:
    return await self.entry(source_type="correction", correction_of_id=of, status=status)

  async def standing(self) -> str | None:
    return await find_standing_registration(self.session, self.company, self.invoice)


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user, await insert_si(session, company, user.id))


class TestFindStandingRegistration:
  async def test_returns_the_posted_registration_verifikat_booked_from_the_invoice(self, world: World, session: AsyncSession, user: User) -> None:
    # Neither another invoice's registration nor another kind of verifikat booked from this one.
    await world.registration(source_id=str(uuid4()))
    await world.registration(source_type="supplier_invoice_paid")
    assert await world.standing() is None
    registration = await world.registration()
    assert await world.standing() == registration
    other = await make_company(session, user)
    assert await find_standing_registration(session, other, world.invoice) is None

  async def test_returns_the_newest_of_several_posted_registrations(self, world: World) -> None:
    """Beyond the TS file's cases: its order and limit."""
    await world.registration(committed_at="2026-01-10T10:00:00Z")
    newest = await world.registration(committed_at="2026-03-10T10:00:00Z")
    await world.registration(committed_at="2026-02-10T10:00:00Z")
    assert await world.standing() == newest

  async def test_returns_none_when_no_registration_stands(self, world: World) -> None:
    await world.registration(status="cancelled")
    assert await world.standing() is None

  @pytest.mark.parametrize("status", ["posted", "reversed"])
  async def test_raises_when_the_registrations_cannot_be_read_so_the_caller_does_not_book_on_a_guess(
    self, world: World, session: AsyncSession, status: str
  ) -> None:
    # The TS reads the posted and then the reversed registrations; one statement reads both here.
    await world.registration(status=status)
    await session.execute(text("ALTER TABLE journal_entries RENAME TO journal_entries_gone"))
    with pytest.raises(DBAPIError, match="journal_entries"):
      await world.standing()

  async def test_returns_the_posted_correction_of_a_reversed_registration_when_no_registration_is_posted(self, world: World) -> None:
    # A storno of a corrected registration released the invoice from the correction; deleting that storno posts the
    # correction again while the invoice names none. Bokför must hand the invoice back to it, not book a second one.
    reversed_ = await world.registration(status="reversed")
    correction = await world.correction(reversed_)
    assert await world.standing() == correction
    # A posted registration comes before it, however old.
    registration = await world.registration(committed_at="2020-01-01T10:00:00Z")
    assert await world.standing() == registration

  async def test_returns_none_when_the_correction_of_the_reversed_registration_is_reversed_too(self, world: World) -> None:
    await world.correction(await world.registration(status="reversed"), status="reversed")
    assert await world.standing() is None

  async def test_returns_none_for_a_registration_reversed_with_no_correction(self, world: World) -> None:
    await world.registration(status="reversed")
    assert await world.standing() is None

  async def test_looks_past_a_reversed_registration_nothing_stands_for(self, world: World) -> None:
    """Beyond the TS file's cases: its loop over the reversed registrations."""
    corrected = await world.registration(status="reversed", committed_at="2026-01-10T10:00:00Z")
    await world.registration(status="reversed", committed_at="2026-02-10T10:00:00Z")
    correction = await world.correction(corrected)
    assert await world.standing() == correction

  async def test_raises_when_the_correction_chain_is_too_long_to_follow(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Beyond the TS file's cases: an exhausted walk is no answer."""

    async def exhausted(*_args: Any) -> LiveEntry:
      return LiveEntry(exhausted=True)

    monkeypatch.setattr(standing_registration, "live_entry_of", exhausted)
    await world.registration(status="reversed")
    with pytest.raises(RuntimeError, match="correction chain too long to follow"):
      await world.standing()
