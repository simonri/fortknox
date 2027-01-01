"""Port of src/lib/legal/__tests__/acceptance.test.ts (10), on real Postgres: a failed read or write is a table renamed
away inside the test's transaction."""

from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.settings import settings
from api.tests.fixtures.pg import insert_company_member, insert_user, seed_company
from api.workspace.acceptance import read_acceptance_state, record_acceptances, record_signup_acceptances, store_analytics_consent
from api.workspace.legal_documents import ACCEPTED_DOCUMENTS, ACCEPTED_VERSIONS, LEGAL_DOCUMENTS
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def take_away(session: AsyncSession, table: str) -> None:
  await session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_away"))


async def acceptance_rows(session: AsyncSession, user_id: UUID) -> list[dict[str, Any]]:
  found = await session.execute(
    text(
      "SELECT company_id, document_key, version, method FROM legal_acceptances WHERE user_id = :u ORDER BY array_position(CAST(:keys AS text[]), document_key)"
    ),
    {"u": user_id, "keys": list(ACCEPTED_DOCUMENTS)},
  )
  return [dict(row) for row in found.mappings()]


async def accept(session: AsyncSession, user_id: UUID, **changed: str) -> None:
  await record_acceptances(session, user_id=user_id, company_id=None, method="accept_all", documents={**ACCEPTED_VERSIONS, **changed})  # type: ignore[dict-item]


async def test_the_documents_match_documents_ts() -> None:
  # src/lib/legal/documents.ts at the pin: path, updatedAt, acceptanceVersion, previousVersionPaths.
  assert {k: (d.path, d.updated_at, d.acceptance_version, d.previous_version_paths) for k, d in LEGAL_DOCUMENTS.items()} == {
    "terms": ("/terms", "2026-11-04", "2026-11-04", ("/terms/2026-10-22",)),
    "privacy": ("/privacy", "2026-11-23", None, ()),
    "dpa": ("/dpa", "2026-11-04", "2026-10-21", ()),
    "subprocessors": ("/subprocessors", "2026-11-04", None, ()),
  }
  assert ACCEPTED_DOCUMENTS == ("terms", "dpa")


class TestReadAcceptanceState:
  async def test_lists_every_document_for_a_person_who_accepted_nothing(self, session: AsyncSession, user: User) -> None:
    assert await read_acceptance_state(session, user.id) == {"pending": ["terms", "dpa"], "analyticsConsent": None}

  async def test_lists_nothing_once_every_current_version_is_accepted_and_returns_the_analytics_choice(self, session: AsyncSession, user: User) -> None:
    await accept(session, user.id)
    await store_analytics_consent(session, user.id, True)
    assert await read_acceptance_state(session, user.id) == {"pending": [], "analyticsConsent": True}
    # Another person's acceptances are not this person's.
    assert (await read_acceptance_state(session, await insert_user(session)))["pending"] == ["terms", "dpa"]

  async def test_asks_again_for_a_document_accepted_only_at_an_older_version(self, session: AsyncSession, user: User) -> None:
    await accept(session, user.id, dpa="2020-01-01")
    await store_analytics_consent(session, user.id, False)
    assert await read_acceptance_state(session, user.id) == {"pending": ["dpa"], "analyticsConsent": False}

  async def test_never_puts_the_prompt_up_on_a_failed_read_and_leaves_analytics_off_when_that_read_fails(self, session: AsyncSession, user: User) -> None:
    await store_analytics_consent(session, user.id, True)
    await take_away(session, "legal_acceptances")
    assert await read_acceptance_state(session, user.id) == {"pending": [], "analyticsConsent": True}
    await take_away(session, "user_preferences")
    assert await read_acceptance_state(session, user.id) == {"pending": [], "analyticsConsent": None}


class TestWrites:
  async def test_records_each_document_once_idempotently(self, session: AsyncSession, user: User) -> None:
    await accept(session, user.id)
    await record_acceptances(session, user_id=user.id, company_id=None, method="accept_documents", documents=ACCEPTED_VERSIONS)
    assert await acceptance_rows(session, user.id) == [
      {"company_id": None, "document_key": key, "version": version, "method": "accept_all"} for key, version in ACCEPTED_VERSIONS.items()
    ]

  async def test_raises_when_the_acceptance_cannot_be_stored(self, session: AsyncSession, user: User) -> None:
    await take_away(session, "legal_acceptances")
    with pytest.raises(RuntimeError, match='Failed to record legal acceptance: relation "legal_acceptances" does not exist'):
      await accept(session, user.id)

  async def test_refuses_a_company_the_insert_policy_refused(self, session: AsyncSession, user: User) -> None:
    """user_company_ids() leaves out companies the person is not in, and those they only invoice for."""
    foreign, invoiced = await seed_company(session), await seed_company(session)
    await insert_company_member(session, invoiced.company_id, user.id, "invoicer")
    for company_id in (foreign.company_id, invoiced.company_id):
      with pytest.raises(RuntimeError, match="row-level security policy"):
        await record_acceptances(session, user_id=user.id, company_id=company_id, method="accept_all", documents=ACCEPTED_VERSIONS)
    assert await acceptance_rows(session, user.id) == []

  async def test_stores_the_analytics_choice_with_when_it_was_made(self, session: AsyncSession, user: User) -> None:
    read = text("SELECT analytics_consent, analytics_consent_at FROM user_preferences WHERE user_id = :u")
    await store_analytics_consent(session, user.id, True)
    first = (await session.execute(read, {"u": user.id})).one()
    await store_analytics_consent(session, user.id, False)
    second = (await session.execute(read, {"u": user.id})).one()
    assert (first.analytics_consent, second.analytics_consent) == (True, False)
    assert second.analytics_consent_at > first.analytics_consent_at


class TestRecordSignupAcceptances:
  async def test_records_every_document_at_its_current_version_with_method_signup_and_no_company(self, session: AsyncSession, user: User) -> None:
    assert await record_signup_acceptances(session, user.id) is True
    assert await acceptance_rows(session, user.id) == [
      {"company_id": None, "document_key": key, "version": version, "method": "signup"} for key, version in ACCEPTED_VERSIONS.items()
    ]

  async def test_never_raises_a_failed_write_answers_false_and_the_signup_goes_on(self, session: AsyncSession, user: User) -> None:
    await take_away(session, "legal_acceptances")
    assert await record_signup_acceptances(session, user.id) is False
    # The signup's own transaction is still usable.
    assert (await session.execute(text("SELECT count(*) FROM users WHERE id = :u"), {"u": user.id})).scalar_one() == 1

  async def test_writes_nothing_on_a_self_hosted_deployment(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SELF_HOSTED", "true")
    assert await record_signup_acceptances(session, user.id) is False
    assert await acceptance_rows(session, user.id) == []
