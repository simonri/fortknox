"""Port of tests/pg/dimension-retag.pg.test.ts: the Tier-2 retro-tagging carve-out of 20260702170000 (dimensions PR6),
the actor pin and flag close of 20260928200000, and the line bag CHECK of 20260928200200 behind the registry lookup.

The mandatory suite from the plan: a flag-less UPDATE of a posted line's dimensions is still blocked; retag is blocked
in closed/locked periods and behind the lock date; amounts (or any non-dimension column) never change under the flag;
the retag never updates without an audit row; the gnubok.allow_delete path is unaffected. Plus registry validation,
role gates, log immutability, mirror sync and the untag path.

Translated: retag_line_dimensions is the Python service api.dimensions.retag_service.retag_line_dimensions
(db_objects: ledger, python_service). Its RAISE EXCEPTIONs are RetagRefused (message and SQLSTATE); a database refusal
under it stays a DBAPIError. A call through the superuser pool (no auth.uid()) is a call without a session user; a
withUserContext call is one under `as_user`; the service-role caller (the MCP approval path) is a call without a
session user that names the actor. The flag cases set gnubok.* with set_config in a savepoint as the TS did in a
transaction of its own, and roll the savepoint back. sanctioned() closes the flag with '' where the SQL wrote 'false'
(the trigger admits only 'true'), so 'closes the carve-out flag' checks it is no longer 'true' (docs/port/DECISIONS.md).
"""

import json
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.dimensions.retag_service import RetagRefused, retag_line_dimensions
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_draft_journal_entry, insert_user, post, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

POSTED_LINE_BLOCKED = "Cannot UPDATE lines of a posted journal entry"


async def insert_posted_tagged_entry(
  session: AsyncSession, seeded: Seeded, *, dimensions: dict[str, Any] | None = None, entry_date: date | None = None, voucher_number: int = 1
) -> tuple[UUID, UUID]:
  entry_id = await insert_draft_journal_entry(session, seeded, voucher_number=voucher_number, **({"entry_date": entry_date} if entry_date else {}))
  line_id = (
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, dimensions)
        VALUES (:e, '5010', 1000, 0, CAST(:dims AS jsonb)) RETURNING id
      """),
      {"e": entry_id, "dims": json.dumps(dimensions or {})},
    )
  ).scalar_one()
  await session.execute(
    text("INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:e, '1930', 0, 1000)"), {"e": entry_id}
  )
  await post(session, entry_id)
  return entry_id, line_id


async def insert_registry_value(
  session: AsyncSession, company_id: UUID, sie_dim_no: int, code: str, *, is_active: bool = True, dim_is_active: bool = True
) -> None:
  dim_id = (
    await session.execute(
      text("""
        INSERT INTO dimensions (company_id, sie_dim_no, name, resets_annually, is_system, is_active)
        VALUES (:c, CAST(:n AS int), 'Dim ' || CAST(:n AS int)::text, true, false, :active)
        ON CONFLICT (company_id, sie_dim_no) DO UPDATE SET is_active = EXCLUDED.is_active
        RETURNING id
      """),
      {"c": company_id, "n": sie_dim_no, "active": dim_is_active},
    )
  ).scalar_one()
  await session.execute(
    text("""
      INSERT INTO dimension_values (company_id, dimension_id, code, name, is_active)
      VALUES (:c, :d, :code, :code, :active)
      ON CONFLICT (company_id, dimension_id, code) DO UPDATE SET is_active = EXCLUDED.is_active
    """),
    {"c": company_id, "d": dim_id, "code": code, "active": is_active},
  )


async def call_retag(
  session: AsyncSession, company_id: UUID, line_id: UUID, dimensions: dict[str, Any], reason: str, actor: UUID | None = None
) -> dict[str, Any]:
  """One retag in a transaction of its own (a savepoint), as each RPC call was."""
  async with session.begin_nested():
    return await retag_line_dimensions(session, company_id, line_id, dimensions, reason, actor)


async def line_state(session: AsyncSession, line_id: UUID) -> Any:
  return (await session.execute(text("SELECT dimensions, cost_center, project, debit_amount FROM journal_entry_lines WHERE id = :id"), {"id": line_id})).one()


async def log_rows(session: AsyncSession, line_id: UUID) -> list[Any]:
  return list((await session.execute(text("SELECT * FROM dimension_retag_log WHERE line_id = :id"), {"id": line_id})).mappings().all())


async def set_flag(session: AsyncSession, flag: str) -> None:
  await session.execute(text("SELECT set_config(:flag, 'true', true)"), {"flag": flag})


async def update_bag(session: AsyncSession, line_id: UUID, bag: str = '{"6":"P001"}') -> None:
  await session.execute(text("UPDATE journal_entry_lines SET dimensions = CAST(:bag AS jsonb) WHERE id = :id"), {"id": line_id, "bag": bag})


class TestDimensionRetagCarveOut:
  async def test_still_blocks_a_flag_less_dimensions_update_on_a_posted_line(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    _, line_id = await insert_posted_tagged_entry(session, seeded)

    async with refused(session, POSTED_LINE_BLOCKED):
      await update_bag(session, line_id)

  async def test_retags_happy_path_dimensions_and_mirrors_updated_and_an_immutable_log_row_written(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_registry_value(session, seeded.company_id, 1, "KS01")
    await insert_registry_value(session, seeded.company_id, 6, "P001")
    # GAMMAL was never registered: old values need no registry presence.
    entry_id, line_id = await insert_posted_tagged_entry(session, seeded, dimensions={"6": "GAMMAL"})

    result = await call_retag(session, seeded.company_id, line_id, {"1": "KS01", "6": "P001"}, "Rätt projekt", seeded.user_id)
    assert result["changed"] is True
    assert result["log_id"]

    line = await line_state(session, line_id)
    assert line.dimensions == {"1": "KS01", "6": "P001"}
    assert line.cost_center == "KS01"
    assert line.project == "P001"

    log = await log_rows(session, line_id)
    assert len(log) == 1
    assert log[0]["old_dimensions"] == {"6": "GAMMAL"}
    assert log[0]["new_dimensions"] == {"1": "KS01", "6": "P001"}
    assert log[0]["actor"] == seeded.user_id
    assert log[0]["reason"] == "Rätt projekt"
    assert log[0]["journal_entry_id"] == entry_id

  async def test_supports_untagging_with_an_empty_bag_and_nulls_the_mirrors(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    _, line_id = await insert_posted_tagged_entry(session, seeded, dimensions={"1": "KS01", "6": "P001"})

    result = await call_retag(session, seeded.company_id, line_id, {}, "Feltaggad rad", seeded.user_id)
    assert result["changed"] is True

    line = await line_state(session, line_id)
    assert line.dimensions == {}
    assert line.cost_center is None
    assert line.project is None

  async def test_is_an_idempotent_no_op_without_a_log_row_when_the_dimensions_are_unchanged(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_registry_value(session, seeded.company_id, 6, "P001")
    _, line_id = await insert_posted_tagged_entry(session, seeded, dimensions={"6": "P001"})

    result = await call_retag(session, seeded.company_id, line_id, {"6": "P001"}, "Ingen ändring", seeded.user_id)
    assert result["changed"] is False
    assert await log_rows(session, line_id) == []

  async def test_never_lets_amounts_or_any_non_dimension_column_change_under_the_flag(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    _, line_id = await insert_posted_tagged_entry(session, seeded)

    # An amount edit smuggled alongside a dimension change: the carve-out must NOT admit it.
    attempt = await session.begin_nested()
    await set_flag(session, "gnubok.allow_dimension_retag")
    async with refused(session, POSTED_LINE_BLOCKED):
      await session.execute(
        text("""UPDATE journal_entry_lines SET dimensions = CAST(:bag AS jsonb), debit_amount = 999999 WHERE id = :id"""),
        {"id": line_id, "bag": '{"6":"P001"}'},
      )
    await attempt.rollback()

    attempt = await session.begin_nested()
    await set_flag(session, "gnubok.allow_dimension_retag")
    async with refused(session, POSTED_LINE_BLOCKED):
      await session.execute(text("UPDATE journal_entry_lines SET line_description = 'hacked' WHERE id = :id"), {"id": line_id})
    await attempt.rollback()

    # A pure dimension diff IS admitted under the flag (the retag's write shape). PR9: the bag alone, the generated
    # mirrors recompute.
    attempt = await session.begin_nested()
    await set_flag(session, "gnubok.allow_dimension_retag")
    await update_bag(session, line_id)
    await attempt.rollback()

    # The flag was transaction-local: outside it, updates are blocked again.
    async with refused(session, POSTED_LINE_BLOCKED):
      await update_bag(session, line_id)

  async def test_rejects_retag_in_closed_and_locked_periods(self, session: AsyncSession) -> None:
    # Post first, then close: the period-lock trigger (correctly) refuses inserts into an already-closed period.
    closed = await seed_company(session)
    _, closed_line = await insert_posted_tagged_entry(session, closed)
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :id"), {"id": closed.fiscal_period_id})
    with pytest.raises(RetagRefused, match="stängd"):
      await call_retag(session, closed.company_id, closed_line, {}, "Testar stängd", closed.user_id)

    locked = await seed_company(session)
    _, locked_line = await insert_posted_tagged_entry(session, locked)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": locked.fiscal_period_id})
    with pytest.raises(RetagRefused, match="låst"):
      await call_retag(session, locked.company_id, locked_line, {}, "Testar låst", locked.user_id)

  async def test_rejects_retag_behind_the_company_lock_date(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    _, line_id = await insert_posted_tagged_entry(session, seeded, entry_date=date(2026, 3, 15))
    await session.execute(
      text("""
        INSERT INTO company_settings (user_id, company_id, bookkeeping_locked_through) VALUES (:u, :c, '2026-06-30')
        ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = '2026-06-30'
      """),
      {"u": seeded.user_id, "c": seeded.company_id},
    )

    with pytest.raises(RetagRefused, match=r"låst t\.o\.m"):
      await call_retag(session, seeded.company_id, line_id, {}, "Bakom låsdatum", seeded.user_id)

  async def test_rejects_viewers_non_members_and_drafts_and_requires_a_reason_and_active_registry_values(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    company_id = seeded.company_id
    await insert_registry_value(session, company_id, 6, "P001")
    await insert_registry_value(session, company_id, 6, "ARKIV", is_active=False)
    _, line_id = await insert_posted_tagged_entry(session, seeded)

    # Viewer
    viewer_id = await insert_user(session)
    await insert_company_member(session, company_id, viewer_id, "viewer")
    with pytest.raises(RetagRefused, match="skrivbehörighet"):
      await call_retag(session, company_id, line_id, {"6": "P001"}, "Som viewer", viewer_id)

    # Complete stranger
    with pytest.raises(RetagRefused, match="skrivbehörighet"):
      await call_retag(session, company_id, line_id, {"6": "P001"}, "Som främling", uuid4())

    # Reason required
    with pytest.raises(RetagRefused, match="(?i)anledning"):
      await call_retag(session, company_id, line_id, {"6": "P001"}, "  ", seeded.user_id)

    # Unknown + archived codes rejected
    with pytest.raises(RetagRefused, match="finns inte som aktivt värde"):
      await call_retag(session, company_id, line_id, {"6": "FINNSEJ"}, "Okänd kod", seeded.user_id)
    with pytest.raises(RetagRefused, match="finns inte som aktivt värde"):
      await call_retag(session, company_id, line_id, {"6": "ARKIV"}, "Arkiverad kod", seeded.user_id)

    # Draft lines are out of scope (edited directly instead)
    draft_id = await insert_draft_journal_entry(session, seeded, voucher_number=99)
    draft_line = (
      await session.execute(
        text("INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:e, '5010', 100, 0) RETURNING id"),
        {"e": draft_id},
      )
    ).scalar_one()
    with pytest.raises(RetagRefused, match="bokförda verifikat"):
      await call_retag(session, company_id, draft_line, {"6": "P001"}, "Utkast", seeded.user_id)

  async def test_cannot_reach_another_companys_lines(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    _, line_id = await insert_posted_tagged_entry(session, a)

    # b's owner passes b's company id but a's line id: not found.
    with pytest.raises(RetagRefused, match="hittades inte"):
      await call_retag(session, b.company_id, line_id, {}, "Cross-tenant", b.user_id)

  async def test_keeps_the_dimension_retag_log_immutable(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_registry_value(session, seeded.company_id, 6, "P001")
    _, line_id = await insert_posted_tagged_entry(session, seeded)
    await call_retag(session, seeded.company_id, line_id, {"6": "P001"}, "Skapa loggrad", seeded.user_id)

    log_id = (await log_rows(session, line_id))[0]["id"]
    async with refused(session, "oföränderlig"):
      await session.execute(text("UPDATE dimension_retag_log SET reason = 'x' WHERE id = :id"), {"id": log_id})
    async with refused(session, "oföränderlig"):
      await session.execute(text("DELETE FROM dimension_retag_log WHERE id = :id"), {"id": log_id})

  async def test_leaves_the_gnubok_allow_delete_bulk_delete_path_unaffected(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id, line_id = await insert_posted_tagged_entry(session, seeded)

    attempt = await session.begin_nested()
    await set_flag(session, "gnubok.allow_delete")
    # Full bypass still deletes posted lines + entries (undo/replace flows).
    await session.execute(text("DELETE FROM journal_entry_lines WHERE id = :id"), {"id": line_id})
    await session.execute(text("DELETE FROM journal_entries WHERE id = :id"), {"id": entry_id})
    await attempt.rollback()


class TestRetagActorAttributionAndCarveOutScope:
  """20260928200000. Owner plus a second writer (role 'member'), two active values, one posted untagged line."""

  async def seed_two_writers(self, session: AsyncSession) -> tuple[Seeded, UUID, UUID]:
    seeded = await seed_company(session)
    member_id = await insert_user(session)
    await insert_company_member(session, seeded.company_id, member_id, "member")
    await insert_registry_value(session, seeded.company_id, 6, "P001")
    await insert_registry_value(session, seeded.company_id, 6, "P002")
    _, line_id = await insert_posted_tagged_entry(session, seeded)
    return seeded, member_id, line_id

  async def test_refuses_a_signed_in_writer_who_names_another_member_as_the_actor(self, session: AsyncSession) -> None:
    seeded, member_id, line_id = await self.seed_two_writers(session)

    async with as_user(session, member_id):
      with pytest.raises(RetagRefused) as raised:
        await call_retag(session, seeded.company_id, line_id, {"6": "P001"}, "Förfalskad utförare", seeded.user_id)
    assert raised.value.sqlstate == "42501"
    assert "annan användare" in raised.value.message

    # Nothing was logged or written under anyone's name.
    assert await log_rows(session, line_id) == []
    assert (await line_state(session, line_id)).dimensions == {}

  async def test_refuses_a_viewer_who_borrows_a_writer_id_at_the_actor_check_before_any_write(self, session: AsyncSession) -> None:
    seeded, _, line_id = await self.seed_two_writers(session)
    viewer_id = await insert_user(session)
    await insert_company_member(session, seeded.company_id, viewer_id, "viewer")

    # Before the pin the borrowed id passed the retag's own writer gate and only the line's writer-role trigger stopped
    # the UPDATE; now the retag refuses the borrowed identity itself.
    async with as_user(session, viewer_id):
      with pytest.raises(RetagRefused) as raised:
        await call_retag(session, seeded.company_id, line_id, {"6": "P001"}, "Lånad behörighet", seeded.user_id)
    assert raised.value.sqlstate == "42501"
    assert "annan användare" in raised.value.message
    assert (await line_state(session, line_id)).dimensions == {}

  async def test_logs_the_signed_in_caller_as_the_actor_for_its_own_id_and_for_none(self, session: AsyncSession) -> None:
    seeded, member_id, line_id = await self.seed_two_writers(session)

    async with as_user(session, member_id):
      own = await call_retag(session, seeded.company_id, line_id, {"6": "P001"}, "Eget användar-id", member_id)
      assert own["changed"] is True

      without_id = await call_retag(session, seeded.company_id, line_id, {"6": "P002"}, "Utan användar-id")
      assert without_id["changed"] is True

      rows = (await session.execute(text("SELECT reason, actor FROM dimension_retag_log WHERE line_id = :id ORDER BY reason"), {"id": line_id})).all()
    assert [tuple(r) for r in rows] == [("Eget användar-id", member_id), ("Utan användar-id", member_id)]

  async def test_keeps_the_named_actor_for_a_trusted_server_caller(self, session: AsyncSession) -> None:
    """'keeps p_user_id for a service-role caller (the MCP approval path)'."""
    seeded, member_id, line_id = await self.seed_two_writers(session)

    await call_retag(session, seeded.company_id, line_id, {"6": "P001"}, "Godkänd via MCP", member_id)

    rows = (await session.execute(text("SELECT actor FROM dimension_retag_log WHERE line_id = :id"), {"id": line_id})).all()
    assert [r[0] for r in rows] == [member_id]

  async def test_closes_the_carve_out_flag_right_after_its_own_update(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_registry_value(session, seeded.company_id, 6, "P001")
    _, line_id = await insert_posted_tagged_entry(session, seeded)
    _, other_line_id = await insert_posted_tagged_entry(session, seeded, voucher_number=2)

    await retag_line_dimensions(session, seeded.company_id, line_id, {"6": "P001"}, "Loggad ändring", seeded.user_id)
    flag = await scalar(session, "SELECT current_setting('gnubok.allow_dimension_retag', true)")
    assert flag != "true"
    assert flag == ""

    # A direct, unlogged UPDATE later in the same transaction is blocked again instead of riding the retag's carve-out.
    async with refused(session, POSTED_LINE_BLOCKED):
      await update_bag(session, other_line_id)


class TestLineBagCheckBehindTheRegistryLookup:
  """20260928200200."""

  async def test_refuses_a_non_string_value_at_the_update_even_when_the_registry_lookup_passes(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_registry_value(session, seeded.company_id, 1, "5")
    _, line_id = await insert_posted_tagged_entry(session, seeded, dimensions={"6": "GAMMAL"})

    # jsonb_each_text turned the JSON number 5 into the registered code '5' (the service reads it the same way), so
    # only the line CHECK stands between this bag and the ledger.
    async with refused(session, "jel_dimensions_well_formed"):
      await retag_line_dimensions(session, seeded.company_id, line_id, {"1": 5}, "Numeriskt värde", seeded.user_id)

    assert (await line_state(session, line_id)).dimensions == {"6": "GAMMAL"}
    assert await log_rows(session, line_id) == []
