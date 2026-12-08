"""Port of tests/pg/company-questions.pg.test.ts: company_questions (migrations 20261119160000 and 20261122220500). One
question per company and fingerprint; a question is open exactly while it has no answered_at, closed exactly when it
has a close_reason; close_note (1 to 300 characters after trimming) and close_evidence (at most eight records) only on
a question closed as settled.

- run (8 cases): the defaults, the unique fingerprint, the status, option, evidence, fingerprint and close CHECKs and
  the fact_id SET NULL as plain SQL, written as the server writes them.
- run (tenancy gate, 2 cases): the member's reads of their own company's questions were RLS; they are the
  CompanyScoped hook (api.companies.scoping.company_scope).
- not ported (1 case): "refuses every write from a member" asserted the authenticated role's refused INSERT, UPDATE
  and DELETE (42501). Fortknox has no client database role (PLAN 4.1 step 4, DECISIONS platform.tests.01); the rows
  are written by the server only (src/lib/questions, agent's port).
"""

import hashlib
import json
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.models.tenancy import CompanyQuestion
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company, set_active_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def fingerprint_of(seed: str) -> str:
  return hashlib.sha256(seed.encode()).hexdigest()


def ref() -> dict[str, str]:
  return {"kind": "transaction", "id": str(uuid4())}


def option(n: int) -> dict[str, str]:
  return {"id": f"o{n}", "label": f"Option {n}"}


async def insert_question(session: AsyncSession, company_id: UUID, *, fingerprint: str | None = None, question: str = "Is there a written agreement?") -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO company_questions (company_id, question, options, evidence, fingerprint)
    VALUES (:c, :q, CAST(:options AS jsonb), CAST(:evidence AS jsonb), :f)
    RETURNING id
    """,
    c=company_id,
    q=question,
    options=json.dumps([{"id": "yes", "label": "Yes"}]),
    evidence=json.dumps([ref()]),
    f=fingerprint or fingerprint_of(str(uuid4())),
  )


async def update(session: AsyncSession, question_id: UUID, assignment: str, **params: Any) -> None:
  await session.execute(text(f"UPDATE company_questions SET {assignment} WHERE id = :id"), {"id": question_id, **params})


async def refuses_check(session: AsyncSession, question_id: UUID, assignment: str, **params: Any) -> None:
  async with refused(session) as refusal:
    await update(session, question_id, assignment, **params)
  assert refusal.sqlstate == "23514", assignment


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> Seeded:
  return await seed_company(session)


class TestCompanyQuestions:
  async def test_starts_a_question_open_with_empty_defaults(self, session: AsyncSession, seeded: Seeded) -> None:
    question_id = await scalar(
      session,
      "INSERT INTO company_questions (company_id, question, fingerprint) VALUES (:c, 'Why?', :f) RETURNING id",
      c=seeded.company_id,
      f=fingerprint_of(str(uuid4())),
    )
    row = (
      await session.execute(
        text("SELECT status, close_reason, options, evidence, answered_at, fact_id FROM company_questions WHERE id = :id"), {"id": question_id}
      )
    ).one()
    assert row._asdict() == {"status": "open", "close_reason": None, "options": [], "evidence": [], "answered_at": None, "fact_id": None}

  async def test_lets_members_read_their_own_companys_questions_only(self, session: AsyncSession, seeded: Seeded) -> None:
    mine = await insert_question(session, seeded.company_id)
    other = await seed_company(session)
    await insert_question(session, other.company_id)
    await set_active_company(session, seeded.user_id, seeded.company_id)

    async with company_scope(session, seeded.user_id, seeded.company_id):
      seen = (await session.execute(select(CompanyQuestion.id))).scalars().all()
    assert seen == [mine]

  async def test_holds_one_question_per_company_and_fingerprint_whatever_its_status(self, session: AsyncSession, seeded: Seeded) -> None:
    fingerprint = fingerprint_of("same records")
    first = await insert_question(session, seeded.company_id, fingerprint=fingerprint)
    async with refused(session) as refusal:
      await insert_question(session, seeded.company_id, fingerprint=fingerprint)
    assert refusal.sqlstate == "23505"

    await update(session, first, "status = 'closed', close_reason = 'settled', answered_at = now()")
    async with refused(session) as refusal:
      await insert_question(session, seeded.company_id, fingerprint=fingerprint)
    assert refusal.sqlstate == "23505"

    other = await seed_company(session)
    assert isinstance(await insert_question(session, other.company_id, fingerprint=fingerprint), UUID)

  async def test_keeps_status_close_reason_and_answered_at_in_step(self, session: AsyncSession, seeded: Seeded) -> None:
    question_id = await insert_question(session, seeded.company_id)
    # Closed needs a reason, and a reason needs closed.
    await refuses_check(session, question_id, "status = 'closed', answered_at = now()")
    await refuses_check(session, question_id, "close_reason = 'settled'")
    # Open has no answered_at; answered and closed have one.
    await refuses_check(session, question_id, "answered_at = now()")
    await refuses_check(session, question_id, "status = 'answered'")
    # A reason outside the list.
    await refuses_check(session, question_id, "status = 'closed', close_reason = 'bored', answered_at = now()")

    await update(session, question_id, "status = 'answered', answer_text = 'An annual payment.', answered_at = now(), answered_via = 'test'")
    row = (await session.execute(text("SELECT status, answer_text FROM company_questions WHERE id = :id"), {"id": question_id})).one()
    assert row._asdict() == {"status": "answered", "answer_text": "An annual payment."}

  async def test_refuses_more_than_three_options_more_than_eight_evidence_references_and_a_malformed_fingerprint(
    self, session: AsyncSession, seeded: Seeded
  ) -> None:
    async def insert(options: list[Any], evidence: list[Any], fingerprint: str) -> None:
      await session.execute(
        text("""
          INSERT INTO company_questions (company_id, question, options, evidence, fingerprint)
          VALUES (:c, 'Why?', CAST(:o AS jsonb), CAST(:e AS jsonb), :f)
        """),
        {"c": seeded.company_id, "o": json.dumps(options), "e": json.dumps(evidence), "f": fingerprint},
      )

    for options, evidence, fingerprint in [
      ([option(n) for n in (1, 2, 3, 4)], [ref()], fingerprint_of(str(uuid4()))),
      ([option(1)], [ref() for _ in range(9)], fingerprint_of(str(uuid4()))),
      ([option(1)], [ref()], "not-a-fingerprint"),
    ]:
      async with refused(session) as refusal:
        await insert(options, evidence, fingerprint)
      assert refusal.sqlstate == "23514"
    await insert([option(n) for n in (1, 2, 3)], [ref() for _ in range(8)], fingerprint_of(str(uuid4())))

  async def test_keeps_the_question_when_the_fact_that_answered_it_is_removed(self, session: AsyncSession, seeded: Seeded) -> None:
    question_id = await insert_question(session, seeded.company_id)
    fact_id = await scalar(
      session,
      "INSERT INTO agent_memory (company_id, kind, content, source) VALUES (:c, 'fact', 'An annual payment.', 'agent_learned') RETURNING id",
      c=seeded.company_id,
    )
    await update(session, question_id, "status = 'answered', fact_id = :f, answered_at = now()", f=fact_id)
    await session.execute(text("DELETE FROM agent_memory WHERE id = :id"), {"id": fact_id})
    row = (await session.execute(text("SELECT status, fact_id FROM company_questions WHERE id = :id"), {"id": question_id})).one()
    assert row._asdict() == {"status": "answered", "fact_id": None}

  async def test_starts_a_question_without_a_close_note_and_with_no_close_evidence_and_lets_a_member_read_both(
    self, session: AsyncSession, seeded: Seeded
  ) -> None:
    question_id = await insert_question(session, seeded.company_id)
    row = (await session.execute(text("SELECT close_note, close_evidence FROM company_questions WHERE id = :id"), {"id": question_id})).one()
    assert row._asdict() == {"close_note": None, "close_evidence": []}

    await update(
      session,
      question_id,
      """status = 'closed', close_reason = 'settled', answered_at = now(),
         close_note = 'Booked against the supplier invoice.', close_evidence = CAST(:e AS jsonb)""",
      e=json.dumps([ref()]),
    )
    await set_active_company(session, seeded.user_id, seeded.company_id)
    async with company_scope(session, seeded.user_id, seeded.company_id):
      seen = (await session.execute(select(CompanyQuestion.close_note, CompanyQuestion.close_evidence).where(CompanyQuestion.id == question_id))).one()
    assert seen.close_note == "Booked against the supplier invoice."
    assert len(seen.close_evidence) == 1

  async def test_holds_a_close_note_to_1_to_300_characters_after_trimming_and_close_evidence_to_an_array_of_at_most_eight(
    self, session: AsyncSession, seeded: Seeded
  ) -> None:
    question_id = await insert_question(session, seeded.company_id)
    settle = "status = 'closed', close_reason = 'settled', answered_at = now(), close_note = :note, close_evidence = CAST(:e AS jsonb)"

    for note, evidence in [
      ("", [ref()]),
      ("   ", [ref()]),
      ("a" * 301, [ref()]),
      ("Booked.", [ref() for _ in range(9)]),
      ("Booked.", {"kind": "transaction"}),
      ("Booked.", "transaction"),
    ]:
      await refuses_check(session, question_id, settle, note=note, e=json.dumps(evidence))

    # 300 characters, counted after trimming, with eight records.
    await update(session, question_id, settle, note=f" {'a' * 300} ", e=json.dumps([ref() for _ in range(8)]))
    # Records without a note, and a settled close with neither.
    await update(session, question_id, settle, note=None, e=json.dumps([ref()]))
    await update(session, question_id, settle, note=None, e=json.dumps([]))

  async def test_holds_a_close_note_and_close_evidence_only_on_a_question_closed_as_settled(self, session: AsyncSession, seeded: Seeded) -> None:
    evidence = json.dumps([ref()])

    # An open question carries neither.
    open_id = await insert_question(session, seeded.company_id)
    await refuses_check(session, open_id, "close_note = 'Booked.'")
    await refuses_check(session, open_id, "close_evidence = CAST(:e AS jsonb)", e=evidence)

    # Nor does an answered one, or one closed with another reason.
    answered = await insert_question(session, seeded.company_id)
    await refuses_check(session, answered, "status = 'answered', answered_at = now(), close_note = 'Booked.', close_evidence = CAST(:e AS jsonb)", e=evidence)
    for reason in ["dont_know", "not_relevant", "withdrawn"]:
      closed = await insert_question(session, seeded.company_id)
      await refuses_check(session, closed, "status = 'closed', close_reason = :r, answered_at = now(), close_note = 'Booked.'", r=reason)
      await refuses_check(
        session, closed, "status = 'closed', close_reason = :r, answered_at = now(), close_evidence = CAST(:e AS jsonb)", r=reason, e=evidence
      )
      await update(session, closed, "status = 'closed', close_reason = :r, answered_at = now()", r=reason)

    # A settled one carries both, and cannot be opened again while it does.
    settled = await insert_question(session, seeded.company_id)
    await update(
      session,
      settled,
      "status = 'closed', close_reason = 'settled', answered_at = now(), close_note = 'Booked.', close_evidence = CAST(:e AS jsonb)",
      e=evidence,
    )
    await refuses_check(session, settled, "status = 'open', close_reason = NULL, answered_at = NULL")
    await update(session, settled, "status = 'open', close_reason = NULL, answered_at = NULL, close_note = NULL, close_evidence = '[]'::jsonb")
    row = (await session.execute(text("SELECT status, close_note, close_evidence FROM company_questions WHERE id = :id"), {"id": settled})).one()
    assert row._asdict() == {"status": "open", "close_note": None, "close_evidence": []}
