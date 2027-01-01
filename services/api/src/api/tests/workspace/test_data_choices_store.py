"""Port of src/lib/legal/__tests__/data-choices-store.test.ts (11), on real Postgres: a failed read is a table renamed
away inside the test's transaction."""

from collections.abc import Iterator
from uuid import UUID

import pytest
from api.companies.permissions import user_company_ids
from api.tests.fixtures.pg import insert_company_member, insert_user, seed_company
from api.workspace import data_choices
from api.workspace.data_choices import (
  companies_with_pooling_off,
  forget_ai_switch,
  is_ai_switched_off,
  is_pooling_on,
  read_company_data_choices,
  set_company_data_choice,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _no_cached_switch() -> Iterator[None]:
  forget_ai_switch()
  yield
  forget_ai_switch()


async def store(session: AsyncSession, company_id: UUID, key: str, enabled: bool) -> None:
  await session.execute(
    text("""INSERT INTO company_capability_config (company_id, capability_key, enabled) VALUES (:c, :k, :e)
            ON CONFLICT (company_id, capability_key) DO UPDATE SET enabled = EXCLUDED.enabled"""),
    {"c": company_id, "k": key, "e": enabled},
  )


async def sandbox(session: AsyncSession, company_id: UUID, user_id: UUID) -> None:
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, is_sandbox) VALUES (:c, :u, true) ON CONFLICT (company_id) DO UPDATE SET is_sandbox = true"),
    {"c": company_id, "u": user_id},
  )


async def rename(session: AsyncSession, table: str, to: str) -> None:
  await session.execute(text(f"ALTER TABLE {table} RENAME TO {to}"))


class TestReadCompanyDataChoices:
  async def test_fills_the_defaults_ai_and_pooling_on_contribution_off(self, session: AsyncSession) -> None:
    ours, theirs = await seed_company(session), await seed_company(session)
    await store(session, theirs.company_id, "ai", False)
    assert await read_company_data_choices(session, ours.company_id) == {"ai": True, "pooling": True, "contribution": False}

  async def test_reads_the_stored_rows_under_their_config_keys(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    for key, enabled in (("ai", False), ("data:pooling", False), ("data:contribution", True), ("contribution", False)):
      await store(session, company.company_id, key, enabled)
    assert await read_company_data_choices(session, company.company_id) == {"ai": False, "pooling": False, "contribution": True}

  async def test_raises_on_a_failed_read_instead_of_showing_a_guess(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    await rename(session, "company_capability_config", "away")
    with pytest.raises(RuntimeError, match="Failed to read data choices: relation"):
      await read_company_data_choices(session, company.company_id)
    with pytest.raises(ValueError, match="not a uuid"):
      await read_company_data_choices(session, "not-a-uuid")


class TestPooling:
  async def test_names_the_companies_that_opted_out(self, session: AsyncSession) -> None:
    company, other = await seed_company(session), await seed_company(session)
    await store(session, other.company_id, "data:pooling", False)
    # An 'ai' switched off, and a pooling choice switched back on, are no opt-out.
    await store(session, company.company_id, "ai", False)
    await store(session, company.company_id, "data:pooling", True)
    assert await companies_with_pooling_off(session, [company.company_id, str(other.company_id), "not-a-uuid"]) == {str(other.company_id)}
    assert await companies_with_pooling_off(session, ["not-a-uuid"]) == set()

  async def test_counts_a_sandbox_company_as_never_pooling(self, session: AsyncSession) -> None:
    company, other = await seed_company(session), await seed_company(session)
    await sandbox(session, company.company_id, company.user_id)
    assert await companies_with_pooling_off(session, [company.company_id, other.company_id]) == {str(company.company_id)}
    await rename(session, "company_settings", "away")
    with pytest.raises(RuntimeError, match="sandbox"):
      await companies_with_pooling_off(session, [company.company_id])

  async def test_is_pooling_on_is_false_for_an_opted_out_company_and_when_the_read_fails(self, session: AsyncSession) -> None:
    company, other = await seed_company(session), await seed_company(session)
    await store(session, company.company_id, "data:pooling", False)
    assert await is_pooling_on(session, company.company_id) is False
    assert await is_pooling_on(session, str(other.company_id)) is True
    await rename(session, "company_capability_config", "away")
    assert await is_pooling_on(session, other.company_id) is False


class TestIsAiSwitchedOff:
  async def test_is_true_only_for_a_stored_false_and_caches_the_answer(self, session: AsyncSession) -> None:
    company = (await seed_company(session)).company_id
    await store(session, company, "ai", False)
    assert await is_ai_switched_off(session, company, 1_000) is True
    await store(session, company, "ai", True)
    # Cached: no second read inside the TTL.
    assert await is_ai_switched_off(session, str(company), 2_000) is True
    assert await is_ai_switched_off(session, company, 40_000) is False

  async def test_answers_off_when_the_read_fails_and_does_not_cache_that(self, session: AsyncSession) -> None:
    company = (await seed_company(session)).company_id
    await rename(session, "company_capability_config", "away")
    assert await is_ai_switched_off(session, company, 1_000) is True
    await rename(session, "away", "company_capability_config")
    assert await is_ai_switched_off(session, company, 1_001) is False


class TestSetCompanyDataChoice:
  async def test_writes_the_config_key_and_who_decided(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    assert company.company_id in await user_company_ids(session, company.user_id)
    result = await set_company_data_choice(session, company_id=company.company_id, choice="pooling", enabled=False, decided_by=company.user_id)
    assert result == data_choices.SetDataChoiceResult(ok=True, unchanged=False, enabled=False)
    row = (
      await session.execute(
        text("SELECT capability_key, enabled, decided_by, decided_actor_type, decided_actor_label FROM company_capability_config WHERE company_id = :c"),
        {"c": company.company_id},
      )
    ).one()
    assert tuple(row) == ("data:pooling", False, company.user_id, "user", None)
    again = await set_company_data_choice(session, company_id=company.company_id, choice="pooling", enabled=False, decided_by=company.user_id)
    assert again == data_choices.SetDataChoiceResult(ok=True, unchanged=True, enabled=False)

  async def test_passes_a_refusal_on_and_raises_on_a_database_error(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    member = await insert_user(session)
    await insert_company_member(session, company.company_id, member, "member")
    refused = await set_company_data_choice(session, company_id=company.company_id, choice="ai", enabled=False, decided_by=member)
    assert refused == data_choices.SetDataChoiceResult(ok=False, code="DATA_CHOICE_ADMIN_REQUIRED")
    await rename(session, "company_capability_config", "away")
    with pytest.raises(RuntimeError, match="set_company_data_choice failed: relation"):
      await set_company_data_choice(session, company_id=company.company_id, choice="ai", enabled=False, decided_by=company.user_id)

  async def test_switching_ai_drops_the_cached_answer_so_this_process_sees_it_at_once(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    assert await is_ai_switched_off(session, company.company_id, 1_000) is False
    await set_company_data_choice(session, company_id=company.company_id, choice="ai", enabled=False, decided_by=company.user_id)
    assert await is_ai_switched_off(session, company.company_id, 1_001) is True

  async def test_the_commit_drops_an_answer_cached_while_the_write_was_open(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    await set_company_data_choice(session, company_id=company.company_id, choice="ai", enabled=False, decided_by=company.user_id)
    # What a model call in another transaction read before the commit.
    data_choices._ai_switch_cache[str(company.company_id)] = (False, 1_000)
    await session.commit()
    assert await is_ai_switched_off(session, company.company_id, 1_001) is True
