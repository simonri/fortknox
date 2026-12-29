"""Port of tests/pg/share-register-setup.pg.test.ts: migration 20261122201347_share_register_setup_and_holder_history.sql.

A holding carried over from an earlier register is entered while the aktiebok is set up and never after; completing the setup needs
shares, happens once, is the owner's or an admin's and is entered in the register; once in use an entry carries the day it is made and
keeps the day of the event; the name and organisationsnummer of a party the register names change only by the owner, an admin or a
write without a session user (Accounted's service role), also inside another row's trigger, and each change is entered as a dated
note; and a holder's replaced identity number and address are kept append-only.

RLS and the admin-only write policy: see test_pg_bolaget_registers. A member's 42501 on SELECT of party_person_private_history was a
grant (PLAN 4.1 step 4); the history keeps to its company instead."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.corporate.share_register import complete_share_register_setup
from api.models.parties import PartyPersonPrivateHistory
from api.tests.corporate.conftest import rollout as rollout
from api.tests.fixtures.pg import Seeded, as_user, refused, scalar, seed_company
from api.tests.integrity.share_register_rows import event, insert_private, member_of, notes, operation, party, refuses, share_class, state
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

COMPLETE = """
  INSERT INTO share_register_settings (company_id, setup_completed_at) VALUES (:c, now())
  ON CONFLICT (company_id) DO UPDATE SET setup_completed_at = now()
"""
AVSTAMNINGSBOLAG = "INSERT INTO share_register_settings (company_id, is_avstamningsbolag) VALUES (:c, true)"
RENAME = "UPDATE parties SET display_name = :name WHERE id = :id"


@dataclass(frozen=True, slots=True)
class Register:
  """A company with one holder of shares 1 to 500, entered as carried over from an earlier register on the opening day. Every date is
  counted from today on the Swedish calendar, so the suite answers the same whenever it runs."""

  company: Seeded
  cls: UUID
  anna: UUID
  today: date

  @property
  def opening(self) -> date:
    return self.today - timedelta(days=300)

  @property
  def later(self) -> date:
    return self.today - timedelta(days=200)


@pytest_asyncio.fixture
async def today(session: AsyncSession) -> date:
  return await scalar(session, "SELECT stockholm_today()")


@pytest_asyncio.fixture
async def register(session: AsyncSession, today: date) -> Register:
  company = await seed_company(session)
  r = Register(company, await share_class(session, company), await party(session, company, "Anna Ek"), today)
  await event(session, company, "ingaende", r.opening, cls=r.cls, to=r.anna, shares=(1, 500))
  return r


async def run(session: AsyncSession, sql: str, **params: Any) -> int:
  return (await session.execute(text(sql), params)).rowcount  # type: ignore[attr-defined, no-any-return]


class TestAHoldingCarriedOverFromAnEarlierRegister:
  async def test_is_entered_while_the_register_is_set_up_and_counts_as_held_shares(self, session: AsyncSession, register: Register) -> None:
    company, cls, anna = register.company, register.cls, register.anna
    assert await state(session, company) == [(anna, 1, 500)]
    # Not yet on the day before it stands.
    assert await state(session, company, register.opening - timedelta(days=1)) == []
    # A share is held once, whatever kind entered it.
    async with refused(session, "SHARE_REGISTER_RANGE_TAKEN"):
      await event(session, company, "ingaende", register.opening, cls=cls, to=anna, shares=(400, 600))

  async def test_needs_the_holder_the_class_and_the_share_numbers_like_a_bildande(self, session: AsyncSession, today: date) -> None:
    async with refused(session) as refusal:
      await event(session, await seed_company(session), "ingaende", today - timedelta(days=300), note="x")
    assert refusal.sqlstate == "23514"


class TestCompletingTheSetup:
  """ABL 5:3."""

  async def test_needs_shares_in_the_register(self, session: AsyncSession) -> None:
    await refuses(session, COMPLETE, "SHARE_REGISTER_EMPTY", c=(await seed_company(session)).company_id)

  async def test_stamps_the_moment_enters_one_dated_note_in_the_register_and_cannot_be_reopened_or_repeated(
    self, session: AsyncSession, register: Register
  ) -> None:
    c, u = register.company.company_id, register.company.user_id
    # The settings row is there already (the roles were seeded): the upsert below updates it.
    await run(session, "INSERT INTO share_register_settings (company_id) VALUES (:c)", c=c)
    # An upsert, as the application writes it: the note is entered once.
    await run(
      session,
      """INSERT INTO share_register_settings (company_id, setup_completed_at, setup_completed_by) VALUES (:c, '2001-01-01', :u)
         ON CONFLICT (company_id) DO UPDATE
           SET setup_completed_at = excluded.setup_completed_at, setup_completed_by = excluded.setup_completed_by""",
      c=c,
      u=u,
    )
    # The database's own moment, not the one the row carried; the acting user as the write without a session user named them.
    settings = await session.execute(
      text("SELECT setup_completed_at > now() - interval '1 hour', setup_completed_by FROM share_register_settings WHERE company_id = :c"), {"c": c}
    )
    assert tuple(settings.one()) == (True, u)
    written = await notes(session, register.company)
    assert len(written) == 1
    assert written[0].note.startswith("Aktieboken är upplagd")
    assert (written[0].event_date, written[0].created_by) == (register.today, u)

    for value in ("NULL", "now() + interval '1 second'"):
      await refuses(session, f"UPDATE share_register_settings SET setup_completed_at = {value} WHERE company_id = :c", "SHARE_REGISTER_SETUP_COMPLETE", c=c)
    # Another setting of the register still changes, and adds no second note.
    await run(session, "UPDATE share_register_settings SET roles_seeded_at = now() WHERE company_id = :c", c=c)
    assert len(await notes(session, register.company)) == 1

  async def test_is_the_owners_or_an_admins_and_names_who_did_it(self, session: AsyncSession, register: Register) -> None:
    company = register.company
    member = operation(session, company, await member_of(session, company, "member"))
    async with company_scope(session, member.user_id, company.company_id):
      assert (await complete_share_register_setup(member, {}, dry_run=False)).code == "FORBIDDEN"
    assert await notes(session, company) == []

    async with as_user(session, company.user_id, company.company_id):
      await run(session, COMPLETE, c=company.company_id)
    by = await scalar(session, "SELECT setup_completed_by FROM share_register_settings WHERE company_id = :c", c=company.company_id)
    assert (by, [n.created_by for n in await notes(session, company)]) == (company.user_id, [company.user_id])

  async def test_is_not_for_an_avstamningsbolag(self, session: AsyncSession, register: Register) -> None:
    await run(session, AVSTAMNINGSBOLAG, c=register.company.company_id)
    await refuses(session, COMPLETE, "SHARE_REGISTER_AVSTAMNINGSBOLAG", c=register.company.company_id)


class TestTheDayAnEntryCarries:
  """ABL 4:37, 5:9, 7:2."""

  async def test_keeps_the_day_of_the_event_while_the_register_is_set_up(self, session: AsyncSession, register: Register) -> None:
    entry = await event(session, register.company, "nyemission", register.later, cls=register.cls, to=register.anna, shares=(501, 600))
    assert (entry["event_date"], entry["occurred_on"]) == (register.later, None)

  async def test_carries_the_day_it_is_made_once_the_register_is_in_use_and_keeps_the_day_of_the_event_beside_it(
    self, session: AsyncSession, register: Register
  ) -> None:
    company, cls, anna, today = register.company, register.cls, register.anna, register.today
    await run(session, COMPLETE, c=company.company_id)
    entry = await event(session, company, "nyemission", register.later, cls=cls, to=anna, shares=(501, 600))
    assert (entry["event_date"], entry["occurred_on"]) == (today, register.later)
    # The register on the day of the event does not show what was entered later.
    assert await state(session, company, register.later) == [(anna, 1, 500)]
    assert await state(session, company) == [(anna, 1, 600)]
    # An entry made for today has no other day to keep.
    same_day = await event(session, company, "nyemission", today, cls=cls, to=anna, shares=(601, 610))
    assert (same_day["event_date"], same_day["occurred_on"]) == (today, None)

  async def test_takes_no_holding_carried_over_from_an_earlier_register_once_in_use(self, session: AsyncSession, register: Register) -> None:
    await run(session, COMPLETE, c=register.company.company_id)
    async with refused(session, "SHARE_REGISTER_SETUP_COMPLETE"):
      await event(session, register.company, "ingaende", register.opening, cls=register.cls, to=register.anna, shares=(501, 600))

  async def test_never_stores_a_day_of_the_event_that_is_not_earlier_than_the_entrys_day(self, session: AsyncSession, register: Register) -> None:
    entry = await session.execute(
      text("""INSERT INTO share_register_events (company_id, event_date, occurred_on, kind, note)
              VALUES (:c, :day, :day, 'anteckning', 'x') RETURNING occurred_on"""),
      {"c": register.company.company_id, "day": register.later},
    )
    assert entry.scalar_one() is None


async def note_texts(session: AsyncSession, company: Seeded) -> list[str]:
  return [n.note for n in await notes(session, company)]


class TestAHoldersNameOrOrganisationsnummerChanges:
  """ABL 5:3, 5:9."""

  async def test_enters_a_dated_note_that_says_what_the_name_was(self, session: AsyncSession, register: Register) -> None:
    await run(session, RENAME, id=register.anna, name="Anna Ek Berg")
    written = await notes(session, register.company)
    assert [(n.note, n.event_date) for n in written] == [("Anna Ek Berg: namnet ändrat från Anna Ek till Anna Ek Berg.", register.today)]

  async def test_notes_an_organisationsnummer_that_is_entered_changed_or_removed(self, session: AsyncSession, today: date) -> None:
    company = await seed_company(session)
    cls, holder = await share_class(session, company), await party(session, company, "Ek Holding AB", "company")
    await event(session, company, "ingaende", today - timedelta(days=300), cls=cls, to=holder, shares=(1, 100))
    await run(session, "UPDATE parties SET org_number = '5560000001' WHERE id = :id", id=holder)
    await run(session, "UPDATE parties SET org_number = NULL WHERE id = :id", id=holder)
    assert await note_texts(session, company) == [
      "Ek Holding AB: organisationsnummer 5560000001 infört.",
      "Ek Holding AB: organisationsnummer 5560000001 borttaget.",
    ]

  async def test_leaves_a_party_the_register_does_not_name_alone_and_a_change_of_anything_else(self, session: AsyncSession, register: Register) -> None:
    customer = await party(session, register.company, "Kund AB", "company", "manual")
    await run(session, RENAME, id=customer, name="Kund Sverige AB")
    await run(session, "UPDATE parties SET legal_name = 'Anna Ek' WHERE id = :id", id=register.anna)
    assert await notes(session, register.company) == []

  async def test_is_the_owners_or_an_admins_and_a_viewers_or_a_members_never(self, session: AsyncSession, register: Register) -> None:
    """ABL 5:7."""
    company, anna = register.company, register.anna
    member, viewer = await member_of(session, company, "member"), await member_of(session, company, "viewer")
    for user_id in (member, viewer):
      async with as_user(session, user_id, company.company_id):
        await refuses(session, RENAME, "SHARE_REGISTER_HOLDER_ADMIN_ONLY", id=anna, name="A. Ek")
    assert await notes(session, company) == []
    # A party the register does not name is theirs to rename as before.
    customer = await party(session, company, "Kund AB", "company", "manual")
    async with as_user(session, member, company.company_id):
      assert await run(session, RENAME, id=customer, name="Kund Sverige AB") == 1

    async with as_user(session, company.user_id, company.company_id):
      await run(session, RENAME, id=anna, name="A. Ek")
    assert [(n.note, n.created_by) for n in await notes(session, company)] == [("A. Ek: namnet ändrat från Anna Ek till A. Ek.", company.user_id)]

  async def test_holds_inside_another_rows_trigger_too(self, session: AsyncSession, today: date) -> None:
    """A member's save of a supplier that would change the party is refused, an owner's goes through and is noted."""
    company = await seed_company(session)
    cls = await share_class(session, company)
    # A supplier without an organisationsnummer, whose party also holds shares.
    created = await session.execute(
      text("INSERT INTO suppliers (company_id, user_id, name) VALUES (:c, :u, 'Ek Holding AB') RETURNING id, party_id"),
      {"c": company.company_id, "u": company.user_id},
    )
    supplier, holder = created.one()
    await event(session, company, "ingaende", today - timedelta(days=300), cls=cls, to=holder, shares=(1, 100))
    member = await member_of(session, company, "member")
    # The supplier row is the member's to change, but its trigger would teach the party its organisationsnummer.
    teach = "UPDATE suppliers SET org_number = '556666-1012' WHERE id = :id"
    async with as_user(session, member, company.company_id):
      await refuses(session, teach, "SHARE_REGISTER_HOLDER_ADMIN_ONLY", id=supplier)
      # Anything else on the supplier is still the member's.
      assert await run(session, "UPDATE suppliers SET email = 'ek@example.com' WHERE id = :id", id=supplier) == 1
    assert await notes(session, company) == []

    async with as_user(session, company.user_id, company.company_id):
      await run(session, teach, id=supplier)
    assert await scalar(session, "SELECT org_number FROM parties WHERE id = :id", id=holder) == "5566661012"
    written = [(n.note, n.created_by) for n in await notes(session, company)]
    assert written == [("Ek Holding AB: organisationsnummer 5566661012 infört.", company.user_id)]

  async def test_lets_a_write_without_a_session_user_change_the_party_and_notes_it(self, session: AsyncSession, register: Register) -> None:
    assert await scalar(session, "SELECT app.current_user_id()") is None
    await run(session, RENAME, id=register.anna, name="Anna Ek Berg")
    assert await note_texts(session, register.company) == ["Anna Ek Berg: namnet ändrat från Anna Ek till Anna Ek Berg."]

  async def test_enters_nothing_for_an_avstamningsbolag_whose_register_is_not_kept_here(self, session: AsyncSession, register: Register) -> None:
    await run(session, AVSTAMNINGSBOLAG, c=register.company.company_id)
    await run(session, RENAME, id=register.anna, name="Anna Berg")
    assert await notes(session, register.company) == []


async def history(session: AsyncSession, party_id: UUID) -> Sequence[Any]:
  rows = await session.execute(
    text("SELECT personnummer_masked, address_line1, city FROM party_person_private_history WHERE party_id = :p ORDER BY replaced_at"), {"p": party_id}
  )
  return [tuple(row) for row in rows]


MOVE = "UPDATE party_person_private SET city = :city WHERE party_id = :p"


class TestWhatAHoldersParticularsWere:
  """party_person_private_history, ABL 5:3."""

  async def test_keeps_the_address_and_the_identity_number_a_holder_had_before_a_change(self, session: AsyncSession, register: Register) -> None:
    anna = register.anna
    await insert_private(session, register.company, anna, city="Lund", hmac="a" * 64)
    await run(session, "UPDATE party_person_private SET address_line1 = 'Nygatan 2', city = 'Malmö' WHERE party_id = :p", p=anna)
    assert await history(session, anna) == [("XXXXXXXX-1234", "Storgatan 1", "Lund")]
    # The same values written again replace nothing.
    await run(session, "UPDATE party_person_private SET city = 'Malmö', email = 'anna@example.com' WHERE party_id = :p", p=anna)
    assert len(await history(session, anna)) == 1

  async def test_keeps_nothing_when_what_was_missing_is_filled_in_and_nothing_for_somebody_the_aktiebok_does_not_name(
    self, session: AsyncSession, register: Register
  ) -> None:
    company, anna = register.company, register.anna
    await insert_private(session, company, anna)
    await run(session, "UPDATE party_person_private SET address_line1 = 'Storgatan 1', city = 'Lund' WHERE party_id = :p", p=anna)
    assert await history(session, anna) == []

    board_member = await party(session, company, "Bo Ek")
    await insert_private(session, company, board_member, city="Lund")
    await run(session, MOVE, p=board_member, city="Malmö")
    assert await history(session, board_member) == []

  async def test_keeps_to_its_company_and_is_append_only(self, session: AsyncSession, register: Register) -> None:
    company, anna = register.company, register.anna
    await insert_private(session, company, anna, city="Lund")
    await run(session, MOVE, p=anna, city="Malmö")

    async def cities(of: Seeded) -> list[str | None]:
      async with company_scope(session, of.user_id, of.company_id):
        return list(await session.scalars(select(PartyPersonPrivateHistory.city).where(PartyPersonPrivateHistory.party_id == anna)))

    assert await cities(company) == ["Lund"]
    assert await cities(await seed_company(session)) == []
    await refuses(session, "UPDATE party_person_private_history SET city = 'X' WHERE party_id = :p", "SHARE_REGISTER_APPEND_ONLY", p=anna)
    await refuses(session, "DELETE FROM party_person_private_history WHERE party_id = :p", "SHARE_REGISTER_APPEND_ONLY", p=anna)
    # No personnummer or address reaches audit_log through the history.
    assert await scalar(session, "SELECT count(*) FROM audit_log WHERE table_name = 'party_person_private_history'") == 0
