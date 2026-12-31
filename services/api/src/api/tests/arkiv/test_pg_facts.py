"""Port of tests/pg/arkiv-facts.pg.test.ts (arkiv phase 5), against the Python ports of record_company_fact and
revert_company_fact (api.companies.facts).

company_facts is bitemporal and append-only: the guard trigger allows closing, deprecating, confirming and adding evidence,
nothing else; one live confirmed value per single-valued predicate and validity window.

Accounted's RLS read policy is the company scope here (PLAN 4.1 step 4, 4.2). Not ported, as RLS/grant plumbing with no
counterpart: the member INSERT of company_facts and the member EXECUTE of revert_company_fact (POST /arkiv/facts/{id}/revert
is the member's path, tests/arkiv/test_facts_findings_routes.py).
"""

import json
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.companies.facts import FactAssertion, record_company_fact, revert_company_fact
from api.companies.scoping import company_scope
from api.models.tenancy import CompanyFact
from api.tests.documents.conftest import row
from api.tests.fixtures.pg import Seeded, insert_user, refused, seed_company
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def s(session: AsyncSession) -> Seeded:
  return await seed_company(session)


async def record(session: AsyncSession, s: Seeded, predicate: str, value: str, *, source_kind: str = "person", **columns: Any) -> UUID:
  return await record_company_fact(
    session,
    FactAssertion(
      company_id=s.company_id,
      subject_kind="company",
      subject_id=s.company_id,
      predicate=predicate,
      value=value,
      value_text=value,
      single_valued=True,
      source_kind=source_kind,
      confidence=1,
      **columns,
    ),
  )


async def fact(session: AsyncSession, fact_id: UUID) -> dict[str, Any]:
  found = await row(
    session, "SELECT value_text, sys_to IS NOT NULL AS closed, rank, supersedes_id, sources, status FROM company_facts WHERE id = :id", id=fact_id
  )
  assert found is not None
  return found


class TestCompanyFacts:
  async def test_records_a_fact_supersedes_it_with_a_new_value_and_only_adds_evidence_for_the_same_value(self, session: AsyncSession, s: Seeded) -> None:
    first = await record(session, s, "vat_period", "helt beskattningsår", evidence={"document_id": "doc-1", "page": 1})
    same = await record(session, s, "vat_period", "helt beskattningsår", evidence={"document_id": "doc-2", "page": 3})
    assert same == first
    assert len((await fact(session, first))["sources"]) == 2
    second = await record(session, s, "vat_period", "kvartal")
    assert second != first
    superseded = await fact(session, first)
    assert (superseded["closed"], superseded["rank"]) == (True, "normal")
    current = await fact(session, second)
    assert (current["closed"], current["supersedes_id"], current["value_text"]) == (False, first, "kvartal")

  async def test_keeps_one_live_confirmed_value_per_single_valued_predicate_and_window(self, session: AsyncSession, s: Seeded) -> None:
    live = await record(session, s, "vat_period", "kvartal")
    async with refused(session, "exclusion constraint"):
      await session.execute(
        text("""
          INSERT INTO company_facts (company_id, subject_kind, subject_id, predicate, value, value_text, source_kind)
          VALUES (:c, 'company', :c, 'vat_period', '"månad"', 'månad', 'person')
        """),
        {"c": s.company_id},
      )
    # A different validity window is a different fact.
    await session.execute(text("UPDATE company_facts SET sys_to = now() WHERE id = :id"), {"id": live})
    until = await record(session, s, "vat_period", "kvartal", valid_to=date(2029, 12, 31))
    later = await record(session, s, "vat_period", "månad", valid_from=date(2030, 1, 1))
    assert [(await fact(session, f))["closed"] for f in (until, later)] == [False, False]

  async def test_never_deletes_and_refuses_every_update_but_closing_deprecating_confirming_and_evidence(self, session: AsyncSession, s: Seeded) -> None:
    fact_id = await record(session, s, "auditor", "Ingen revisor")

    async def change(sql: str) -> None:
      await session.execute(text(f"{sql} WHERE id = :id"), {"id": fact_id})

    async with refused(session, "never deleted"):
      await change("DELETE FROM company_facts")
    async with refused(session, "immutable"):
      await change("UPDATE company_facts SET value_text = 'x'")
    async with refused(session, "company_facts_check|deprecation_reason"):
      await change("UPDATE company_facts SET rank = 'deprecated'")
    await change("""UPDATE company_facts SET sources = sources || '[{"document_id":"doc-9"}]'\\:\\:jsonb""")
    await change("UPDATE company_facts SET rank = 'deprecated', deprecation_reason = 'fel'")
    async with refused(session, "stays deprecated"):
      await change("UPDATE company_facts SET rank = 'normal', deprecation_reason = NULL")
    after = await fact(session, fact_id)
    assert (after["value_text"], after["rank"], after["sources"]) == ("Ingen revisor", "deprecated", [{"document_id": "doc-9"}])

  async def test_requires_an_approver_on_an_agent_fact_and_lets_revert_deprecate_and_reinstate_in_one_call(self, session: AsyncSession, s: Seeded) -> None:
    async with refused(session, "company_facts_check"):
      await record(session, s, "registered_office", "Stockholm", source_kind="agent")
    before = await record(session, s, "registered_office", "Stockholm")
    after = await record(session, s, "registered_office", "Göteborg", source_kind="agent", approved_by_user_id=s.user_id)
    reinstated = await revert_company_fact(session, after, "fel stad")
    assert reinstated is not None
    reverted = await fact(session, after)
    assert (reverted["rank"], reverted["closed"]) == ("deprecated", True)
    current = await fact(session, reinstated)
    assert (current["value_text"], current["closed"], current["supersedes_id"]) == ("Stockholm", False, after)
    assert (await fact(session, before))["closed"] is True
    assert await revert_company_fact(session, after, "igen") is None

  async def test_lets_members_read_and_shows_strangers_nothing(self, session: AsyncSession, s: Seeded) -> None:
    await record(session, s, "auditor", "Ingen revisor")
    stranger = await insert_user(session)

    async def read(user_id: UUID) -> int | None:
      async with company_scope(session, user_id, s.company_id):
        return await session.scalar(select(func.count(CompanyFact.id)).where(CompanyFact.company_id == s.company_id))

    assert await read(s.user_id) == 1
    assert await read(stranger) == 0

  async def test_accepts_the_proposal_operation_type(self, session: AsyncSession, s: Seeded) -> None:
    async def propose(operation_type: str, title: str) -> None:
      await session.execute(
        text("INSERT INTO pending_operations (user_id, company_id, operation_type, title, params) VALUES (:u, :c, :o, :t, CAST(:p AS jsonb))"),
        {"u": s.user_id, "c": s.company_id, "o": operation_type, "t": title, "p": json.dumps({})},
      )

    await propose("arkiv_propose_fact", "Faktum")
    async with refused(session, "pending_operations_operation_type_check"):
      await propose("arkiv_delete_fact", "x")
