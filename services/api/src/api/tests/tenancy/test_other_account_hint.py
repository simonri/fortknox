"""Port of src/lib/company/__tests__/other-account-hint.test.ts (12 cases).

The per-table mocks become companies and journal entries in the test database. The two cases that asserted the
probe's PostgREST filters (company-scoped, chunked by 100) count the probes the service runs instead; the service
client is the same session here, so 'fails soft to false when the service client throws' makes the cross-account read
fail."""

from uuid import UUID

import pytest
from api.companies import other_account_hint
from api.companies.other_account_hint import should_show_other_account_hint
from api.models.user import User
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_draft_journal_entry, insert_fiscal_period, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORG = "5560125790"


async def own_company(session: AsyncSession, user: User, org_number: str | None = ORG) -> UUID:
  company_id = await insert_company(session, user.id)
  await insert_company_member(session, company_id, user.id, "owner")
  await session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": org_number, "c": company_id})
  return company_id


async def other_account_company(session: AsyncSession, org_number: str = ORG) -> UUID:
  stranger = await insert_user(session)
  company_id = await insert_company(session, stranger)
  await insert_company_member(session, company_id, stranger, "owner")
  await session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": org_number, "c": company_id})
  return company_id


async def add_entry(session: AsyncSession, company_id: UUID) -> None:
  owner = (await session.execute(text("SELECT created_by FROM companies WHERE id = :c"), {"c": company_id})).scalar_one()
  period_id = await insert_fiscal_period(session, owner, company_id)
  await insert_draft_journal_entry(session, Seeded(owner, company_id, period_id))


@pytest.fixture
def probes(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
  calls: list[list[str]] = []
  original = other_account_hint.has_any_journal_entry

  async def counting(session: AsyncSession, company_ids: list[str]) -> bool:
    calls.append(list(company_ids))
    return await original(session, company_ids)

  monkeypatch.setattr(other_account_hint, "has_any_journal_entry", counting)
  return calls


class TestShouldShowOtherAccountHint:
  async def test_is_false_when_the_account_has_journal_entries(self, session: AsyncSession, user: User, probes: list[list[str]]) -> None:
    company_id = await own_company(session, user)
    await add_entry(session, company_id)
    await add_entry(session, await other_account_company(session))
    assert await should_show_other_account_hint(session, user.id) is False
    # The own-account probe answered; the cross-account probe never ran.
    assert len(probes) == 1

  async def test_scopes_the_own_account_probe_to_the_callers_companies(self, session: AsyncSession, user: User, probes: list[list[str]]) -> None:
    company_id = await own_company(session, user)
    await add_entry(session, company_id)
    assert await should_show_other_account_hint(session, user.id) is False
    assert probes == [[str(company_id)]]

  async def test_chunks_the_probe_and_stops_at_the_first_company_with_entries(self, session: AsyncSession, user: User) -> None:
    ids = [await own_company(session, user) for _ in range(250)]
    ordered = sorted(str(i) for i in ids)
    # Only a company in the second chunk has entries: the third chunk never runs.
    await add_entry(session, UUID(ordered[150]))
    statements: list[int] = []
    original = other_account_hint.has_any_journal_entry

    async def chunk_sizes(session_: AsyncSession, company_ids: list[str]) -> bool:
      size = other_account_hint.PROBE_CHUNK_SIZE
      for i in range(0, len(company_ids), size):
        chunk = company_ids[i : i + size]
        statements.append(len(chunk))
        if await original(session_, chunk):
          return True
      return False

    monkey = pytest.MonkeyPatch()
    monkey.setattr(other_account_hint, "has_any_journal_entry", chunk_sizes)
    try:
      assert await should_show_other_account_hint(session, user.id) is False
    finally:
      monkey.undo()
    assert statements == [100, 100]

  async def test_is_true_when_the_account_is_empty_and_a_same_orgnr_company_elsewhere_has_entries(self, session: AsyncSession, user: User) -> None:
    await own_company(session, user)
    await add_entry(session, await other_account_company(session))
    assert await should_show_other_account_hint(session, user.id) is True

  async def test_is_false_when_the_same_orgnr_company_elsewhere_is_also_empty(self, session: AsyncSession, user: User) -> None:
    await own_company(session, user)
    await other_account_company(session)
    assert await should_show_other_account_hint(session, user.id) is False

  async def test_is_false_when_no_other_account_shares_the_org_number(self, session: AsyncSession, user: User) -> None:
    await own_company(session, user)
    await add_entry(session, await other_account_company(session, "5566778899"))
    assert await should_show_other_account_hint(session, user.id) is False

  async def test_is_false_when_the_user_has_no_companies(self, session: AsyncSession, user: User) -> None:
    assert await should_show_other_account_hint(session, user.id) is False

  async def test_is_false_when_own_companies_have_no_org_number(self, session: AsyncSession, user: User, probes: list[list[str]]) -> None:
    await own_company(session, user, None)
    assert await should_show_other_account_hint(session, user.id) is False
    assert len(probes) == 1

  async def test_reads_the_callers_companies_through_their_memberships_never_companies_by_rls_alone(
    self, session: AsyncSession, user: User, probes: list[list[str]]
  ) -> None:
    company_id = await own_company(session, user)
    await add_entry(session, company_id)
    # A company the caller created but is no member of is not theirs.
    created = await insert_company(session, user.id)
    await add_entry(session, created)
    assert await should_show_other_account_hint(session, user.id) is False
    assert probes == [[str(company_id)]]

  async def test_leaves_out_an_archived_company_and_one_the_caller_cannot_read(self, session: AsyncSession, user: User, probes: list[list[str]]) -> None:
    archived = await own_company(session, user)
    await session.execute(text("UPDATE companies SET archived_at = '2026-01-01T00:00:00Z' WHERE id = :c"), {"c": archived})
    await insert_company(session, user.id)
    company_id = await own_company(session, user)
    await add_entry(session, company_id)
    assert await should_show_other_account_hint(session, user.id) is False
    assert probes == [[str(company_id)]]

  async def test_fails_soft_to_false_on_query_errors(self, session: AsyncSession, user: User) -> None:
    await own_company(session, user)
    await session.execute(text("ALTER TABLE company_members RENAME TO company_members_unavailable"))
    assert await should_show_other_account_hint(session, user.id) is False

  async def test_fails_soft_to_false_when_the_cross_account_read_throws(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    await own_company(session, user)
    await add_entry(session, await other_account_company(session))
    calls = 0
    original = other_account_hint.has_any_journal_entry

    async def failing_second(session_: AsyncSession, company_ids: list[str]) -> bool:
      nonlocal calls
      calls += 1
      if calls == 2:
        raise RuntimeError("no service key")
      return await original(session_, company_ids)

    monkeypatch.setattr(other_account_hint, "has_any_journal_entry", failing_second)
    assert await should_show_other_account_hint(session, user.id) is False
