"""Port of src/lib/notifications/__tests__/member-email.test.ts, on Postgres. resolve_company_admin_emails has no case in the TS file."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.documents.repository import Fetched
from api.notifications import repository, service
from api.notifications.service import resolve_company_admin_emails, resolve_member_email, resolve_member_emails
from api.tests.banking.enable_banking_harness import RecordingLog
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> RecordingLog:
  recorder = RecordingLog()
  monkeypatch.setattr(service, "log", recorder)
  return recorder


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[list[UUID]]:
  """The users whose profiles were read."""
  asked: list[list[UUID]] = []
  read = repository.read_profile_emails

  async def recorded(session: AsyncSession, user_ids: Any) -> Fetched:
    asked.append(list(user_ids))
    return await read(session, user_ids)

  monkeypatch.setattr(repository, "read_profile_emails", recorded)
  return asked


def fail(patch: pytest.MonkeyPatch, read: str, message: str) -> None:
  async def failed(*_: Any) -> Fetched:
    return Fetched(rows=[], error={"message": message})

  patch.setattr(repository, read, failed)


async def person(session: AsyncSession, company: UUID | None, email: str | None, *, role: str = "admin", deleted: bool = False) -> UUID:
  user = await insert_user(session)
  await session.execute(
    text("""INSERT INTO profiles (id, email, deleted_at) VALUES (:id, :email, CASE WHEN :deleted THEN now() END)
            ON CONFLICT (id) DO UPDATE SET email = EXCLUDED.email, deleted_at = EXCLUDED.deleted_at"""),
    {"id": user, "email": email, "deleted": deleted},
  )
  if company:
    await insert_company_member(session, company, user, role)
  return user


@pytest.fixture
def warned(log: RecordingLog) -> Any:
  return lambda: [message for message, _ in log.calls["warn"]]


async def new_company(session: AsyncSession) -> UUID:
  return await insert_company(session, await insert_user(session))


class TestResolveMemberEmail:
  async def test_resolves_an_active_member_to_their_profile_email(self, session: AsyncSession) -> None:
    company = await new_company(session)
    member = await person(session, company, "user@example.com")
    assert await resolve_member_email(session, company, member) == "user@example.com"
    assert await resolve_member_email(session, str(company), str(member)) == "user@example.com"

  async def test_returns_none_for_a_user_who_is_no_longer_a_member_without_reading_their_profile(self, session: AsyncSession, reads: list[Any]) -> None:
    company, elsewhere = await new_company(session), await new_company(session)
    former = await person(session, elsewhere, "user@example.com")
    assert await resolve_member_email(session, company, former) is None
    assert reads == []

  async def test_returns_none_when_the_profile_has_no_email(self, session: AsyncSession) -> None:
    company = await new_company(session)
    assert await resolve_member_email(session, company, await person(session, company, None)) is None

  async def test_logs_and_returns_none_on_a_member_query_error(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, warned: Any) -> None:
    fail(monkeypatch, "read_members", "permission denied for table company_members")
    assert await resolve_member_email(session, uuid4(), uuid4()) is None
    assert warned() == ["could not read company members for notification recipient"]

  async def test_logs_and_returns_none_on_a_profile_query_error(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, warned: Any) -> None:
    company = await new_company(session)
    member = await person(session, company, "user@example.com")
    fail(monkeypatch, "read_profile_emails", "timeout")
    assert await resolve_member_email(session, company, member) is None
    assert warned() == ["could not read profile email for notification recipient"]


class TestResolveMemberEmails:
  async def test_keys_each_active_member_to_their_address(self, session: AsyncSession, reads: list[Any]) -> None:
    company = await new_company(session)
    member = await person(session, company, " anna@example.se ")
    deleted = await person(session, company, "gone@example.se", deleted=True)
    blank = await person(session, company, "  ")
    former = await person(session, None, "former@example.se")
    assert await resolve_member_emails(session, company, [member, deleted, blank, former]) == {str(member): "anna@example.se"}
    # Only members' profiles are read.
    assert [set(asked) for asked in reads] == [{member, deleted, blank}]

  async def test_reads_nothing_for_nobody(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, warned: Any) -> None:
    fail(monkeypatch, "read_members", "must not be read")
    assert await resolve_member_emails(session, uuid4(), []) == {}
    assert warned() == []


class TestResolveCompanyAdminEmails:
  async def test_answers_the_owners_and_admins_once_each(self, session: AsyncSession) -> None:
    company = await new_company(session)
    await person(session, company, " Anna@Example.se ", role="owner")
    await person(session, company, "anna@example.se")
    await person(session, company, "bo@example.se")
    await person(session, company, "gone@example.se", deleted=True)
    await person(session, company, "member@example.se", role="member")
    assert sorted(await resolve_company_admin_emails(session, company)) == ["anna@example.se", "bo@example.se"]

  async def test_a_failed_read_is_nobody(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, warned: Any) -> None:
    fail(monkeypatch, "read_members_with_role", "timeout")
    assert await resolve_company_admin_emails(session, uuid4()) == []
    assert warned() == ["could not read company members for notification recipients"]
