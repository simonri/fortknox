"""Port of tests/pg/company-skills.pg.test.ts (its scenario is tests/pg/company-skills.sql): a company's and a
firm's own instructions (company_skills).

The SQL was one DO block that switched between the owner, a firm owner, a viewer and another company's owner under
RLS and `SET ROLE authenticated`. Here:

- kept: the scope and size CHECKs, the submission's body hash (guard_company_skill_change), the firm instruction,
  the withdrawal back to private, and the audit row naming the owner;
- kept with their expected values but strict xfail: the author's scope move, the frozen submitted text and the forged
  review evidence. guard_company_skill_change refuses them only when `current_user = 'authenticated'`, a role
  Fortknox does not have, so its trusted-caller branch lets them through (FOLLOWUPS: tenancy decides when it ports
  the writes; the service has to refuse them, or the trigger has to read app.actor_type());
- dropped (RLS, PLAN 4.1 step 4; the company_skills_* policy rows): the cross-company insert, the refused delete of
  submitted evidence, the inherited firm read, the member's refused firm edit, the viewer's read and insert, and
  another tenant seeing nothing.
"""

from uuid import UUID

import pytest
from api.tests.fixtures.pg import as_user, insert_user, refused, scalar
from api.tests.integrity.knowledge_rows import company_with_owner, insert_skill, insert_team, member_of
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROLE_GATED = pytest.mark.xfail(
  strict=True,
  reason="guard_company_skill_change refuses this only for current_user = 'authenticated' (no such role in Fortknox; FOLLOWUPS)",
)

SUBMIT = text("UPDATE company_skills SET share_status = 'submitted', author_handle = 'skill-test-author', share_confirmed_at = now() WHERE id = :id")


async def _owner_and_skill(session: AsyncSession) -> tuple[UUID, UUID, UUID, UUID]:
  """(owner, company_a, company_b, own_id): the owner's private instruction in company A."""
  owner, company_a = await company_with_owner(session, "Skill test A")
  _, company_b = await company_with_owner(session, "Skill test B")
  async with as_user(session, owner, company_a):
    own_id = await insert_skill(session, company_id=company_a, created_by=owner, name="Own", description="Private instruction", body="Review before booking.")
  return owner, company_a, company_b, own_id


async def test_scope_and_size_are_constraints(session: AsyncSession) -> None:
  owner, company_a = await company_with_owner(session, "Skill test A")
  firm_id = await insert_team(session, owner, "Skill test firm")
  async with refused(session) as missing:  # Missing scope was accepted
    await insert_skill(session, created_by=owner, name="None", description="Desc", body="Body")
  assert (missing.sqlstate, missing.constraint) == ("23514", "company_skills_one_scope")
  async with refused(session) as both:  # Two scopes were accepted
    await insert_skill(session, company_id=company_a, team_id=firm_id, created_by=owner, name="Both", description="Desc", body="Body")
  assert (both.sqlstate, both.constraint) == ("23514", "company_skills_one_scope")
  async with refused(session) as big:  # UTF-8 byte cap was not enforced (16385 x 2 bytes > 32768)
    await insert_skill(session, company_id=company_a, created_by=owner, name="Big", description="Desc", body="å" * 16385)
  assert (big.sqlstate, big.constraint) == ("23514", "company_skills_content")


async def test_submission_firm_instruction_withdrawal_and_audit(session: AsyncSession) -> None:
  owner, company_a, _, own_id = await _owner_and_skill(session)
  firm_owner = await insert_user(session)
  firm_id = await insert_team(session, firm_owner, "Skill test firm")
  await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": firm_id, "u": firm_owner})
  await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"t": firm_id, "c": company_a})
  await member_of(session, company_a, "viewer")

  async with as_user(session, owner, company_a):
    await session.execute(SUBMIT, {"id": own_id})
  # Submission did not capture a body hash
  assert await scalar(session, "SELECT length(submission_body_hash) FROM company_skills WHERE id = :id", id=own_id) == 64
  assert await scalar(session, "SELECT submission_body_hash = encode(sha256(convert_to(body, 'UTF8')), 'hex') FROM company_skills WHERE id = :id", id=own_id)

  async with as_user(session, firm_owner):
    firm_skill = await insert_skill(
      session, team_id=firm_id, created_by=firm_owner, name="Firm", description="Shared instruction", body="Explain uncertain mappings."
    )
  assert await scalar(session, "SELECT team_id FROM company_skills WHERE id = :id", id=firm_skill) == firm_id

  # Withdrawing returns it to private (20260926172514); the old dead-end state is gone.
  async with as_user(session, owner, company_a):
    await session.execute(text("UPDATE company_skills SET share_status = 'private' WHERE id = :id"), {"id": own_id})
  # Withdrawal did not return the instruction to private
  assert await scalar(session, "SELECT share_status FROM company_skills WHERE id = :id", id=own_id) == "private"

  # Missing skill audit evidence
  assert (
    await scalar(session, "SELECT count(*) FROM audit_log WHERE table_name = 'company_skills' AND record_id = :id AND actor_id = :u", id=own_id, u=owner) > 0
  )


@ROLE_GATED
async def test_the_author_cannot_move_the_scope(session: AsyncSession) -> None:
  owner, company_a, company_b, own_id = await _owner_and_skill(session)
  async with as_user(session, owner, company_a), refused(session) as moved:  # Scope mutation was accepted
    await session.execute(text("UPDATE company_skills SET company_id = :b WHERE id = :id"), {"b": company_b, "id": own_id})
  assert moved.sqlstate == "42501"


@ROLE_GATED
async def test_submitted_text_is_frozen(session: AsyncSession) -> None:
  owner, company_a, _, own_id = await _owner_and_skill(session)
  async with as_user(session, owner, company_a):
    await session.execute(SUBMIT, {"id": own_id})
    async with refused(session) as changed:  # Submitted text changed
      await session.execute(text("UPDATE company_skills SET body = 'Changed after consent' WHERE id = :id"), {"id": own_id})
  assert changed.sqlstate == "42501"


@ROLE_GATED
async def test_the_author_cannot_forge_review_evidence(session: AsyncSession) -> None:
  owner, company_a, _, own_id = await _owner_and_skill(session)
  async with as_user(session, owner, company_a):
    await session.execute(SUBMIT, {"id": own_id})
    async with refused(session) as forged:  # Author forged review evidence
      await session.execute(text("UPDATE company_skills SET share_status = 'published', reviewed_at = now() WHERE id = :id"), {"id": own_id})
  assert forged.sqlstate == "42501"
