"""Port of tests/pg/bolaget-registers.pg.test.ts: migrations 20261029210000_bolaget_registers.sql (and the VALIDATE in
20261029210100) and 20261118150000_share_register_admin_and_integrity.sql.

Only an owner or admin writes the registers, an entry is refused when the register has moved on since it was checked, a share
class change adds a dated note, the aktiebok is append-only and numbered in sequence, the replay refuses a share held twice or a
transfer of shares the transferor does not hold, a rattelse voids an entry, roles are end-dated never deleted, the personnummer
table never reaches audit_log, and every register keeps to its company.

RLS for a session is the CompanyScoped hook (company_scope, PLAN 4.2) and the kept enforce_company_writer_role (42501). The
owner-or-admin half of the write policies is a check of api.corporate.share_register, so the member is refused there (FORBIDDEN).
Without counterpart (PLAN 4.1 step 4, no client database roles): the 42501 of a member's SELECT and INSERT on party_person_private;
a member's DELETE of a share class (no service deletes one)."""

import re
from uuid import UUID

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.corporate.share_register import create_share_class, load_share_events, register_share_event, set_avstamningsbolag, update_share_class
from api.models.corporate import ShareRegisterEvent
from api.models.parties import PartyPersonPrivate
from api.models.platform import ShareClass
from api.models.tenancy import CompanyRole
from api.tests.corporate.conftest import rollout as rollout
from api.tests.fixtures.pg import Seeded, as_user, constraint_definition, insert_user, refused, scalar, seed_company
from api.tests.integrity.share_register_rows import NOTE, event, insert_private, member_of, notes, operation, party, refuses, share_class, state
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def c(session: AsyncSession) -> Seeded:
  return await seed_company(session)


async def run(session: AsyncSession, sql: str, **params: object) -> int:
  return (await session.execute(text(sql), params)).rowcount  # type: ignore[attr-defined, no-any-return]


class TestNumberingAndAppendOnly:
  async def test_numbers_entries_in_sequence_per_company_and_refuses_update_and_delete(self, session: AsyncSession, c: Seeded) -> None:
    cls, anna = await share_class(session, c), await party(session, c, "Anna")
    first = await event(session, c, "bildande", "2020-01-10", cls=cls, to=anna, shares=(1, 500))
    second = await event(session, c, "nyemission", "2021-01-10", cls=cls, to=anna, shares=(501, 600))
    assert [first["event_number"], second["event_number"]] == [1, 2]
    # Another company starts at 1.
    other = await seed_company(session)
    other_cls, bo = await share_class(session, other), await party(session, other, "Bo")
    assert (await event(session, other, "bildande", "2020-01-10", cls=other_cls, to=bo, shares=(1, 10)))["event_number"] == 1

    await refuses(session, "UPDATE share_register_events SET note = 'x' WHERE id = :id", "SHARE_REGISTER_APPEND_ONLY", id=first["id"])
    await refuses(session, "DELETE FROM share_register_events WHERE id = :id", "SHARE_REGISTER_APPEND_ONLY", id=first["id"])

  async def test_refuses_an_entry_without_the_fields_its_kind_needs(self, session: AsyncSession, c: Seeded) -> None:
    cls = await share_class(session, c, "S")
    async with refused(session) as transfer:
      await event(session, c, "overlatelse", "2021-01-01", cls=cls, shares=(1, 2))
    async with refused(session) as correction:
      await event(session, c, "rattelse", "2021-01-01")
    assert (transfer.sqlstate, correction.sqlstate) == ("23514", "23514")


class TestTheReplay:
  async def test_refuses_an_issue_on_share_numbers_already_held(self, session: AsyncSession, c: Seeded) -> None:
    cls, anna, bo = await share_class(session, c), await party(session, c, "Anna"), await party(session, c, "Bo")
    await event(session, c, "bildande", "2020-01-10", cls=cls, to=anna, shares=(1, 500))
    async with refused(session, "SHARE_REGISTER_RANGE_TAKEN"):
      await event(session, c, "nyemission", "2021-01-10", cls=cls, to=bo, shares=(400, 700))
    assert await scalar(session, "SELECT count(*) FROM share_register_events WHERE company_id = :c", c=c.company_id) == 1

  async def test_moves_only_shares_the_transferor_holds_on_the_transfer_date_and_answers_the_state_as_of_a_date(self, session: AsyncSession, c: Seeded) -> None:
    cls, anna, bo = await share_class(session, c), await party(session, c, "Anna"), await party(session, c, "Bo")
    await event(session, c, "bildande", "2020-01-10", cls=cls, to=anna, shares=(1, 100))
    for day, from_, to, shares in (
      ("2021-01-01", bo, anna, (1, 10)),
      ("2019-01-01", anna, bo, (1, 10)),
      ("2021-01-01", anna, bo, (90, 110)),
    ):
      async with refused(session, "SHARE_REGISTER_NOT_HELD"):
        await event(session, c, "overlatelse", day, cls=cls, from_=from_, to=to, shares=shares, reason="kop")

    transfer = await event(session, c, "overlatelse", "2021-01-01", cls=cls, from_=anna, to=bo, shares=(41, 60), reason="gava")
    day_before = await scalar(session, "SELECT event_date - 1 FROM share_register_events WHERE id = :id", id=transfer["id"])
    assert await state(session, c, day_before) == [(anna, 1, 100)]
    assert await state(session, c) == [(anna, 1, 40), (bo, 41, 60), (anna, 61, 100)]
    # Bo's shares cannot be given away by Anna afterwards.
    async with refused(session, "SHARE_REGISTER_NOT_HELD"):
      await event(session, c, "indragning", "2022-01-01", cls=cls, from_=anna, shares=(41, 50))

  async def test_renumbers_on_a_split_and_refuses_a_misaligned_sammanlaggning(self, session: AsyncSession, c: Seeded) -> None:
    cls, anna, bo = await share_class(session, c), await party(session, c, "Anna"), await party(session, c, "Bo")
    await event(session, c, "bildande", "2020-01-10", cls=cls, to=anna, shares=(1, 3))
    await event(session, c, "bildande", "2020-01-10", cls=cls, to=bo, shares=(4, 10))
    await event(session, c, "split", "2021-01-01", ratio=10)
    assert await state(session, c) == [(anna, 1, 30), (bo, 31, 100)]
    async with refused(session, "SHARE_REGISTER_RATIO_MISALIGNED"):
      await event(session, c, "sammanlaggning", "2022-01-01", ratio=20)

  async def test_voids_an_entry_with_a_rattelse_and_accepts_the_corrected_entry_beside_it(self, session: AsyncSession, c: Seeded) -> None:
    cls = await share_class(session, c)
    anna, bo, cia = await party(session, c, "Anna"), await party(session, c, "Bo"), await party(session, c, "Cia")
    await event(session, c, "bildande", "2020-01-10", cls=cls, to=anna, shares=(1, 100))
    wrong = await event(session, c, "overlatelse", "2021-01-01", cls=cls, from_=anna, to=bo, shares=(1, 50), reason="kop")
    fix = await event(session, c, "rattelse", "2021-02-01", corrects=wrong["id"], note="Fel köpare")
    await event(session, c, "overlatelse", "2021-01-01", cls=cls, from_=anna, to=cia, shares=(1, 50), reason="kop")
    assert await state(session, c) == [(cia, 1, 50), (anna, 51, 100)]
    # A rattelse is not itself corrected, and an entry is voided once.
    async with refused(session, "SHARE_REGISTER_CORRECTION_INVALID"):
      await event(session, c, "rattelse", "2021-03-01", corrects=fix["id"], note="x")
    async with refused(session) as twice:
      await event(session, c, "rattelse", "2021-03-01", corrects=wrong["id"], note="x")
    assert twice.sqlstate == "23505"

  async def test_refuses_a_void_that_leaves_later_entries_without_the_shares_they_moved(self, session: AsyncSession, c: Seeded) -> None:
    cls, anna, bo = await share_class(session, c), await party(session, c, "Anna"), await party(session, c, "Bo")
    issue = await event(session, c, "nyemission", "2020-01-10", cls=cls, to=anna, shares=(1, 10))
    await event(session, c, "overlatelse", "2021-01-01", cls=cls, from_=anna, to=bo, shares=(1, 10), reason="kop")
    async with refused(session, "SHARE_REGISTER_NOT_HELD"):
      await event(session, c, "rattelse", "2021-02-01", corrects=issue["id"], note="x")

  async def test_takes_no_entries_for_an_avstamningsbolag(self, session: AsyncSession, c: Seeded) -> None:
    cls, anna = await share_class(session, c), await party(session, c, "Anna")
    await run(session, "INSERT INTO share_register_settings (company_id, is_avstamningsbolag) VALUES (:c, true)", c=c.company_id)
    async with refused(session, "SHARE_REGISTER_AVSTAMNINGSBOLAG"):
      await event(session, c, "bildande", "2020-01-10", cls=cls, to=anna, shares=(1, 10))


class TestAktiebokTenancy:
  async def test_shows_a_company_only_its_own_entries_lets_its_owner_write_and_a_viewer_only_read(self, session: AsyncSession, c: Seeded) -> None:
    b = await seed_company(session)
    cls, holder = await share_class(session, c, "R"), await party(session, c, "Rut")
    entry = await event(session, c, "bildande", "2020-01-10", cls=cls, to=holder, shares=(9001, 9010))
    viewer = await member_of(session, c, "viewer")

    async def seen(user_id: UUID, company_id: UUID) -> list[UUID]:
      async with company_scope(session, user_id, company_id):
        return list(await session.scalars(select(ShareRegisterEvent.id).where(ShareRegisterEvent.id == entry["id"])))

    assert await seen(b.user_id, b.company_id) == []
    assert await seen(c.user_id, c.company_id) == [entry["id"]]
    assert await seen(viewer, c.company_id) == [entry["id"]]
    # What the register's state is replayed from, asked for with the other company's id.
    async with company_scope(session, b.user_id, b.company_id):
      assert await load_share_events(session, c.company_id) == []

    for user_id in (b.user_id, viewer):
      async with as_user(session, user_id, c.company_id):
        await refuses(session, NOTE, sqlstate="42501", c=c.company_id)
    async with as_user(session, c.user_id, c.company_id):
      assert await run(session, NOTE, c=c.company_id) == 1


class TestTheOwnerOrAnAdminWritesIt:
  """ABL 5:7."""

  async def test_refuses_a_member_an_entry_a_share_class_and_the_avstamningsbolag_switch_and_takes_them_from_an_admin(
    self, session: AsyncSession, c: Seeded
  ) -> None:
    cls = await share_class(session, c)
    member = operation(session, c, await member_of(session, c, "member"))
    admin = operation(session, c, await member_of(session, c, "admin"))
    note = {"kind": "anteckning", "event_date": "2021-01-01", "note": "x"}
    class_b = {"code": "B", "votes_per_share": 1}
    async with company_scope(session, member.user_id, c.company_id):
      assert (await register_share_event(member, note, dry_run=False)).code == "FORBIDDEN"
      assert (await create_share_class(member, class_b)).code == "FORBIDDEN"
      assert (await update_share_class(member, str(cls), {"votes_per_share": 10}, dry_run=False)).code == "FORBIDDEN"
      with pytest.raises(PermissionError):
        await set_avstamningsbolag(member, True)
      # The member still reads the register.
      assert list(await session.scalars(select(ShareClass.id))) == [cls]
    assert await notes(session, c) == []

    async with company_scope(session, admin.user_id, c.company_id):
      assert (await register_share_event(admin, note, dry_run=False)).ok
      assert (await create_share_class(admin, class_b)).ok
      assert (await update_share_class(admin, str(cls), {"votes_per_share": 10}, dry_run=False)).ok
      await set_avstamningsbolag(admin, False)
    assert await scalar(session, "SELECT count(*) FROM share_classes WHERE company_id = :c", c=c.company_id) == 2
    assert await scalar(session, "SELECT is_avstamningsbolag FROM share_register_settings WHERE company_id = :c", c=c.company_id) is False

  async def test_records_the_signed_in_caller_as_the_writer_whatever_the_row_says(self, session: AsyncSession, c: Seeded) -> None:
    someone_else = await insert_user(session)
    async with as_user(session, c.user_id, c.company_id):
      created_by = await scalar(
        session,
        """INSERT INTO share_register_events (company_id, event_date, kind, note, created_by)
           VALUES (:c, '2021-01-01', 'anteckning', 'x', :u) RETURNING created_by""",
        c=c.company_id,
        u=someone_else,
      )
    assert created_by == c.user_id
    # A write without a session user names the acting user itself (an API key, an approved proposal).
    by_service = await event(session, c, "anteckning", "2021-01-01", note="x")
    assert await scalar(session, "SELECT created_by FROM share_register_events WHERE id = :id", id=by_service["id"]) == c.user_id


BASED_ON = """
  INSERT INTO share_register_events (company_id, event_date, kind, note, based_on_event_number)
  VALUES (:c, '2021-01-01', 'anteckning', :note, :based_on) RETURNING event_number
"""

DATED = "INSERT INTO share_register_events (company_id, event_date, kind, note) VALUES (:c, stockholm_today() + CAST(:days AS int), 'anteckning', 'x')"


class TestAnEntryIsTiedToTheRegisterItWasCheckedAgainst:
  async def test_takes_an_entry_checked_against_the_newest_entry_and_refuses_one_checked_against_an_older_register(
    self, session: AsyncSession, c: Seeded
  ) -> None:
    assert await scalar(session, BASED_ON, c=c.company_id, note="first", based_on=0) == 1
    # Two entries were checked while the register stood at entry 1: the first gets in, the second is refused.
    assert await scalar(session, BASED_ON, c=c.company_id, note="second", based_on=1) == 2
    await refuses(session, BASED_ON, "SHARE_REGISTER_STALE", c=c.company_id, note="late", based_on=1)
    await refuses(session, BASED_ON, "SHARE_REGISTER_STALE", c=c.company_id, note="ahead", based_on=7)
    # An entry that carries no number is not checked (a migration, the note a share class change adds).
    assert await scalar(session, BASED_ON, c=c.company_id, note="unchecked", based_on=None) == 3

  async def test_refuses_an_entry_dated_after_today_on_the_swedish_calendar(self, session: AsyncSession, c: Seeded) -> None:
    await refuses(session, DATED, "BOLAGET_DATES_INVALID", c=c.company_id, days=1)
    assert await run(session, DATED, c=c.company_id, days=0) == 1

  async def test_refuses_a_rattelse_reference_on_an_entry_that_is_not_a_rattelse(self, session: AsyncSession, c: Seeded) -> None:
    first = await event(session, c, "anteckning", "2021-01-01", note="x")
    async with refused(session) as refusal:
      await event(session, c, "anteckning", "2021-01-02", note="y", corrects=first["id"])
    assert refusal.sqlstate == "23514"
    # The entry can still be voided: the reference above took no slot in the once-only index.
    fix = await event(session, c, "rattelse", "2021-01-03", note="fel", corrects=first["id"])
    assert fix["event_number"] == 2


class TestAShareClassChangeIsADatedNote:
  """ABL 5:5 p. 5, 5:9."""

  async def test_adds_an_anteckning_naming_what_changed_in_the_transaction_that_changes_the_class(self, session: AsyncSession, c: Seeded) -> None:
    cls, anna = await share_class(session, c), await party(session, c, "Anna")
    # Before the first entry a class is only being set up: no note.
    await run(session, "UPDATE share_classes SET forbehall_hembud = true WHERE id = :id", id=cls)
    assert await notes(session, c) == []

    await event(session, c, "bildande", "2020-01-10", cls=cls, to=anna, shares=(1, 100))
    await run(session, "UPDATE share_classes SET votes_per_share = 0.1, forbehall_hembud = false, forbehall_samtycke = true WHERE id = :id", id=cls)
    written = await notes(session, c)
    assert [(n.event_number, n.note, n.event_date) for n in written] == [
      (
        2,
        "Aktieslag A: röstvärdet ändrat från 1 till 0,1; samtyckesförbehåll (4 kap. 8 § ABL) infört; hembudsförbehåll (4 kap. 27 § ABL) borttaget.",
        written[0].today,
      )
    ]
    # The holdings are untouched and the history still replays.
    assert await state(session, c) == [(anna, 1, 100)]

    # A name or a reference to the bolagsordning is not what the aktiebok says about the shares: no note.
    await run(session, "UPDATE share_classes SET name = 'Stamaktier', bolagsordning_reference = '§ 5' WHERE id = :id", id=cls)
    assert await scalar(session, "SELECT count(*) FROM share_register_events WHERE company_id = :c", c=c.company_id) == 2

  async def test_refuses_the_change_to_a_member_note_and_all_and_lets_an_admin_make_both(self, session: AsyncSession, c: Seeded) -> None:
    cls, anna = await share_class(session, c), await party(session, c, "Anna")
    await event(session, c, "bildande", "2020-01-10", cls=cls, to=anna, shares=(1, 100))
    member = operation(session, c, await member_of(session, c, "member"))
    async with company_scope(session, member.user_id, c.company_id):
      assert (await update_share_class(member, str(cls), {"votes_per_share": 10}, dry_run=False)).code == "FORBIDDEN"
    assert await notes(session, c) == []

    admin = await member_of(session, c, "admin")
    async with as_user(session, admin, c.company_id):
      await run(session, "UPDATE share_classes SET votes_per_share = 10 WHERE id = :id", id=cls)
    assert [(n.note, n.created_by) for n in await notes(session, c)] == [("Aktieslag A: röstvärdet ändrat från 1 till 10.", admin)]


ASSESSMENT = """
  INSERT INTO beneficial_owner_assessments (company_id, assessed_on, basis, conclusion, owners)
  VALUES (:c, '2026-10-29', 'Aktieboken', 'no_beneficial_owner', CAST(:owners AS jsonb)) RETURNING id
"""


class TestRolesOverTime:
  async def test_end_dates_a_role_once_and_never_changes_who_or_what_nor_deletes_it(self, session: AsyncSession, c: Seeded) -> None:
    person = await party(session, c, "Styrelse Person")
    role = await scalar(
      session,
      """INSERT INTO company_roles (company_id, party_id, role, valid_from, source)
         VALUES (:c, :p, 'styrelseledamot', '2020-01-01', 'person') RETURNING id""",
      c=c.company_id,
      p=person,
    )
    await refuses(session, "UPDATE company_roles SET role = 'vd' WHERE id = :id", "COMPANY_ROLE_APPEND_ONLY", id=role)
    await run(session, "UPDATE company_roles SET valid_to = '2024-06-30' WHERE id = :id", id=role)
    await refuses(session, "UPDATE company_roles SET valid_to = '2024-07-31' WHERE id = :id", "COMPANY_ROLE_ALREADY_ENDED", id=role)
    await refuses(session, "DELETE FROM company_roles WHERE id = :id", "COMPANY_ROLE_APPEND_ONLY", id=role)
    await refuses(
      session,
      """INSERT INTO company_roles (company_id, party_id, role, valid_from, valid_to, source)
         VALUES (:c, :p, 'vd', '2020-01-01', '2019-01-01', 'person')""",
      sqlstate="23514",
      c=c.company_id,
      p=person,
    )
    b = await seed_company(session)
    async with company_scope(session, b.user_id, b.company_id):
      assert list(await session.scalars(select(CompanyRole.id).where(CompanyRole.id == role))) == []

  async def test_keeps_a_beneficial_owner_assessment_as_made(self, session: AsyncSession, c: Seeded) -> None:
    made = await scalar(session, ASSESSMENT, c=c.company_id, owners="[]")
    await refuses(session, "UPDATE beneficial_owner_assessments SET basis = 'x' WHERE id = :id", "BENEFICIAL_OWNER_APPEND_ONLY", id=made)
    await refuses(session, "DELETE FROM beneficial_owner_assessments WHERE id = :id", "BENEFICIAL_OWNER_APPEND_ONLY", id=made)
    await refuses(session, ASSESSMENT, sqlstate="23514", c=c.company_id, owners='[{"party_id":"x"}]')


class TestPartyPersonPrivate:
  async def test_keeps_to_its_company_and_never_reaches_audit_log(self, session: AsyncSession, c: Seeded) -> None:
    person = await party(session, c, "Privat Person")
    await insert_private(session, c, person, city="Stockholm", hmac="a" * 64)

    async def cities(company: Seeded) -> list[str | None]:
      async with company_scope(session, company.user_id, company.company_id):
        return list(await session.scalars(select(PartyPersonPrivate.city).where(PartyPersonPrivate.party_id == person)))

    assert await cities(await seed_company(session)) == []
    assert await cities(c) == ["Stockholm"]
    logged = await scalar(
      session,
      """SELECT count(*) FROM audit_log
          WHERE table_name = 'party_person_private' OR (company_id = :c AND new_state::text LIKE '%XXXXXXXX-1234%')""",
      c=c.company_id,
    )
    assert logged == 0

  async def test_holds_one_person_per_personnummer_within_a_company(self, session: AsyncSession, c: Seeded) -> None:
    one, two = await party(session, c, "Ett"), await party(session, c, "Två")
    await insert_private(session, c, one, hmac="b" * 64)
    async with refused(session) as refusal:
      await insert_private(session, c, two, hmac="b" * 64)
    assert refusal.sqlstate == "23505"


class TestPartiesOrigin:
  """The list written out (20261118150000, validated in 20261118150100)."""

  async def test_holds_the_seven_origins_validated_and_refuses_any_other(self, session: AsyncSession, c: Seeded) -> None:
    definition, validated = await constraint_definition(session, "parties", "parties_origin_check")
    assert validated
    assert sorted(re.findall(r"'([a-z_]+)'::text", definition)) == ["backfill", "bank", "bolaget", "document", "import", "ledger", "manual"]
    async with refused(session) as refusal:
      await party(session, c, "X", origin="other")
    assert refusal.sqlstate == "23514"


class TestChecksExpandedByTheMigration:
  async def test_accepts_parties_of_origin_bolaget_and_the_bolaget_pending_operation_types(self, session: AsyncSession, c: Seeded) -> None:
    assert await party(session, c, "Origin Test")
    for operation_type in (
      "register_share_event",
      "create_share_class",
      "update_share_class",
      "add_company_role",
      "end_company_role",
      "set_signatory_rule",
      "confirm_beneficial_owners",
    ):
      proposal = "INSERT INTO pending_operations (user_id, company_id, operation_type, title) VALUES (:u, :c, :t, 'test')"
      assert await run(session, proposal, u=c.user_id, c=c.company_id, t=operation_type) == 1
