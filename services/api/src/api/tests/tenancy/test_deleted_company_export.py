"""Port of src/lib/company/__tests__/deleted-company-export.test.ts (api.companies.deleted_company_export), against
real Postgres: the queued mock's rows are seeded, and the TS's findCall checks on the filters become rows the filters
must leave out (another user's, a plain member's, a live company's)."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.companies.deleted_company_export import (
  DELETED_COMPANY_EXPORT_MONTHS,
  DeletedCompanyExport,
  DeletedCompanyExportAccess,
  DeletedCompanyReadError,
  authorize_deleted_company_export,
  export_window_ends_on,
  is_export_window_open,
  list_deleted_company_exports,
)
from api.models.user import User
from api.tests.fixtures.pg import insert_user
from api.tests.tenancy.conftest import make_company
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession


def at(iso: str) -> datetime:
  return datetime.fromisoformat(iso).astimezone(UTC)


# Deleted 2026-11-02 at 11:00 Stockholm time: the window ends 2028-05-02.
ARCHIVED = at("2026-11-02T10:00:00+00:00")
NOW = at("2027-01-15T12:00:00+00:00")


async def deleted(session: AsyncSession, user: User | UUID, name: str, archived_at: datetime | None, *, role: str = "owner") -> UUID:
  company = await make_company(session, user, name=name, role=role, active=False)
  await session.execute(text("UPDATE companies SET archived_at = :at WHERE id = :c"), {"at": archived_at, "c": company})
  return company


async def display_name(session: AsyncSession, company: UUID, name: str) -> None:
  await session.execute(text("INSERT INTO company_settings (company_id, company_name) VALUES (:c, :n)"), {"c": company, "n": name})


async def reset_source(session: AsyncSession, user: User, source: UUID) -> None:
  replacement = await make_company(session, user, name="Replacement AB", active=False)
  await session.execute(
    text("""
      INSERT INTO company_migration_resets (source_company_id, replacement_company_id, actor_id, reason, confirmation_snapshot, source_counts)
      VALUES (:s, :r, :u, 'deleted-company export test of a reset source', '{}'::jsonb, '{}'::jsonb)
    """),
    {"s": source, "r": replacement, "u": user.id},
  )


def failing_reads(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  async def failing(*_: Any, **__: Any) -> Any:
    raise OperationalError("SELECT", {}, Exception("boom"))

  monkeypatch.setattr(session, "execute", failing)


class TestExportWindowEndsOn:
  def test_is_18_calendar_months_after_the_swedish_day_of_the_deletion(self) -> None:
    assert DELETED_COMPANY_EXPORT_MONTHS == 18
    assert export_window_ends_on(ARCHIVED) == "2028-05-02"

  def test_counts_from_the_swedish_calendar_day_not_the_utc_one(self) -> None:
    # 23:30 UTC on Nov 1 is 00:30 on Nov 2 in Stockholm.
    assert export_window_ends_on(at("2026-11-01T23:30:00+00:00")) == "2028-05-02"

  def test_clamps_to_the_last_day_of_the_target_month(self) -> None:
    assert export_window_ends_on(at("2026-08-31T10:00:00+00:00")) == "2028-02-29"


class TestIsExportWindowOpen:
  def test_is_open_up_to_and_including_the_last_day_closed_the_day_after(self) -> None:
    assert is_export_window_open(ARCHIVED, at("2028-05-02T20:00:00+00:00")) is True
    assert is_export_window_open(ARCHIVED, at("2028-05-03T08:00:00+00:00")) is False


@pytest.mark.asyncio
class TestListDeletedCompanyExports:
  async def test_lists_open_windows_only_newest_deletion_first_with_the_name_the_ui_showed(self, session: AsyncSession, user: User) -> None:
    old = await deleted(session, user, "Old AB", at("2026-03-01T10:00:00+00:00"))
    new = await deleted(session, user, "New AB", at("2026-12-01T10:00:00+00:00"), role="admin")
    await display_name(session, new, "New Display AB")
    # Deleted more than 18 months before NOW: left out.
    await deleted(session, user, "Closed AB", at("2025-06-01T10:00:00+00:00"))
    # Left out by the membership filter: a plain member's, a live company, another person's.
    await deleted(session, user, "Member AB", at("2026-12-01T10:00:00+00:00"), role="member")
    await deleted(session, user, "Live AB", None)
    await deleted(session, await insert_user(session), "Other AB", at("2026-12-01T10:00:00+00:00"))

    assert await list_deleted_company_exports(session, user.id, NOW) == [
      DeletedCompanyExport(id=str(new), name="New Display AB", archivedAt="2026-12-01T10:00:00+00:00", exportUntil="2028-06-01"),
      DeletedCompanyExport(id=str(old), name="Old AB", archivedAt="2026-03-01T10:00:00+00:00", exportUntil="2027-09-01"),
    ]

  async def test_leaves_out_the_retained_source_of_a_migration_reset(self, session: AsyncSession, user: User) -> None:
    kept = await deleted(session, user, "Deleted AB", at("2026-12-01T10:00:00+00:00"))
    source = await deleted(session, user, "Reset AB", at("2026-12-02T10:00:00+00:00"))
    await reset_source(session, user, source)
    assert [c["id"] for c in await list_deleted_company_exports(session, user.id, NOW)] == [str(kept)]

  async def test_answers_an_empty_list_without_reading_names_when_nothing_is_deleted(self, session: AsyncSession, user: User) -> None:
    await make_company(session, user)
    reads: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
      reads.append(statement)

    engine = session.bind.sync_engine  # type: ignore[union-attr]
    event.listen(engine, "before_cursor_execute", record)
    try:
      assert await list_deleted_company_exports(session, user.id, NOW) == []
    finally:
      event.remove(engine, "before_cursor_execute", record)
    assert not [r for r in reads if "company_settings" in r or "company_migration_resets" in r]

  async def test_throws_on_a_failed_read(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    failing_reads(session, monkeypatch)
    with pytest.raises(DeletedCompanyReadError, match="boom"):
      await list_deleted_company_exports(session, user.id, NOW)


@pytest.mark.asyncio
class TestAuthorizeDeletedCompanyExport:
  async def test_allows_an_owner_of_a_deleted_company_inside_the_window(self, session: AsyncSession, user: User) -> None:
    company = await deleted(session, user, "Acme AB", ARCHIVED)
    assert await authorize_deleted_company_export(session, user.id, company, NOW) == DeletedCompanyExportAccess(
      ok=True, company=DeletedCompanyExport(id=str(company), name="Acme AB", archivedAt="2026-11-02T10:00:00+00:00", exportUntil="2028-05-02")
    )

  async def test_answers_not_found_for_a_person_with_no_membership(self, session: AsyncSession, user: User) -> None:
    company = await deleted(session, user, "Acme AB", ARCHIVED)
    result = await authorize_deleted_company_export(session, await insert_user(session), company, NOW)
    assert (result.ok, result.reason) == (False, "not_found")

  async def test_answers_not_found_for_a_plain_member_only_owners_and_admins_export(self, session: AsyncSession, user: User) -> None:
    company = await deleted(session, user, "Acme AB", ARCHIVED, role="member")
    result = await authorize_deleted_company_export(session, user.id, company, NOW)
    assert (result.ok, result.reason) == (False, "not_found")

  async def test_answers_not_found_for_a_company_that_is_not_deleted(self, session: AsyncSession, user: User) -> None:
    company = await deleted(session, user, "Acme AB", None)
    result = await authorize_deleted_company_export(session, user.id, company, NOW)
    assert (result.ok, result.reason) == (False, "not_found")

  async def test_answers_not_found_for_the_retained_source_of_a_migration_reset(self, session: AsyncSession, user: User) -> None:
    company = await deleted(session, user, "Acme AB", ARCHIVED)
    await reset_source(session, user, company)
    result = await authorize_deleted_company_export(session, user.id, company, NOW)
    assert (result.ok, result.reason) == (False, "not_found")

  async def test_answers_window_closed_after_the_18_months(self, session: AsyncSession, user: User) -> None:
    company = await deleted(session, user, "Acme AB", ARCHIVED)
    assert await authorize_deleted_company_export(session, user.id, company, at("2028-05-03T08:00:00+00:00")) == DeletedCompanyExportAccess(
      ok=False, reason="window_closed", export_until="2028-05-02"
    )

  async def test_throws_on_a_failed_read(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    failing_reads(session, monkeypatch)
    with pytest.raises(DeletedCompanyReadError, match="boom"):
      await authorize_deleted_company_export(session, user.id, user.id, NOW)
