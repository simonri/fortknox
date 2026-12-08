"""Port of tests/pg/security-role-gates-and-posting-integrity.pg.test.ts (migration 20260902093000: the high items of
the 2026-09-01 security audit).

  A. viewer role cannot write, including through membership-only SECURITY DEFINER RPCs (table-level guard).
  B. admin cannot seize the owner seat (company_members.user_id, invitation role owner, team_members
     self-promotion); companies.team_id/archived_at are owner-only and team attachment needs team membership.
  C. direct statements cannot insert posted headers, add lines under posted headers, or post a draft with a voucher
     number the sequence never issued; the engine's own direct shapes still work.
  D. create_document_version refuses viewers and foreign storage paths; leftover grants tightened.
     (validate_version_chain, gated here too, was dropped in 20261012100300 with no caller left.)

Accounted's withUserContext is as_user (app.user_id), which the kept triggers read (enforce_company_writer_role via
jwt_caller_is_end_user, the member/team/company role guards via app.current_user_id()).

- needs_stub: next_voucher_number and commit_journal_entry (bookkeeping),
  create_document_version (documents).
- 'refuses a direct posted header insert, accepts a draft' is split: the member's direct draft insert runs, the
  posted-header refusal is in the strict xfail below.
- strict xfail, expected values kept: the C refusals. enforce_journal_entry_insert_shape and the sequence and
  posted-line checks of enforce_journal_entry_immutability / enforce_journal_entry_line_immutability fire only for
  `current_user IN ('anon', 'authenticated')`, roles Fortknox does not have, so those statements are refused only by
  api.bookkeeping.engine (FOLLOWUPS, decided with the engine port).
- 'team admin cannot promote themselves; owner can; first owner self-insert still works': the first owner of a fresh
  team is self-inserted by ensure_user_team, ported as api.teams.service.ensure_user_team.
- dropped: 'companies_insert refuses attaching a new company to a foreign team' (an RLS WITH CHECK, PLAN 4.1 step 4;
  the companies_insert policy row stays open for tenancy), 'validate_version_chain answers not found to non-members
  and is not anon-callable' (the RPC is dropped: no TS or SQL caller; its other half is an anon grant).
- 'tightens the leftover grants': its function-grant assertions are dropped (PLAN 4.1 step 4); its last assertion, that
  no seed_asset_categories function exists, is a schema fact and runs.
- The companies_insert foreign-team refusal now rests on the tenancy service alone; the policy row
  companies.companies_insert stays open for tenancy (FOLLOWUPS).
"""

from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.service import commit_journal_entry, next_voucher_number
from api.documents.service import create_document_version
from api.teams.service import ensure_user_team
from api.tests.fixtures.pg import (
  as_user,
  insert_balanced_lines,
  insert_company_member,
  insert_draft_journal_entry,
  insert_posted_journal_entry,
  insert_user,
  refused,
  scalar,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROLE_GATED = pytest.mark.xfail(
  strict=True,
  reason="the journal insert-shape, voucher-sequence and posted-line checks fire only for current_user IN ('anon', 'authenticated') (FOLLOWUPS)",
)


@dataclass(frozen=True, slots=True)
class WithRoles:
  company_id: UUID
  fiscal_period_id: UUID
  owner: UUID
  admin: UUID
  member: UUID
  viewer: UUID


async def seed_with_roles(session: AsyncSession) -> WithRoles:
  seeded = await seed_company(session)
  roles: dict[str, UUID] = {}
  for role in ("admin", "member", "viewer"):
    roles[role] = await insert_user(session)
    await insert_company_member(session, seeded.company_id, roles[role], role)
  return WithRoles(seeded.company_id, seeded.fiscal_period_id, seeded.user_id, roles["admin"], roles["member"], roles["viewer"])


async def returning(session: AsyncSession, sql: str, **params: object) -> list[dict[str, object]]:
  return [dict(row) for row in (await session.execute(text(sql), params)).mappings()]


INSERT_EMPLOYEE = """
  INSERT INTO employees (company_id, user_id, first_name, last_name, personnummer, personnummer_last4, employment_type, employment_start,
                         employment_degree, salary_type)
  VALUES (:c, :u, :first, :last, :pnr, :last4, 'employee', '2026-01-01', 100, 'monthly') RETURNING id
"""


class TestAViewerRoleCannotWrite:
  async def test_blocks_a_viewer_inserting_into_a_membership_only_table_and_lets_a_member_through(self, session: AsyncSession) -> None:
    roles = await seed_with_roles(session)
    async with as_user(session, roles.viewer):
      async with refused(session) as refusal:
        await returning(session, INSERT_EMPLOYEE, c=roles.company_id, u=roles.viewer, first="Eva", last="Viewer", pnr="199001011234", last4="1234")
    assert refusal.sqlstate == "42501"

    async with as_user(session, roles.member):
      rows = await returning(session, INSERT_EMPLOYEE, c=roles.company_id, u=roles.member, first="Max", last="Member", pnr="199001011235", last4="1235")
    assert len(rows) == 1

  async def test_blocks_a_viewer_burning_voucher_numbers_through_next_voucher_number(self, session: AsyncSession) -> None:
    roles = await seed_with_roles(session)
    async with as_user(session, roles.viewer):
      with pytest.raises(Exception) as raised:
        await next_voucher_number(session, roles.company_id, roles.fiscal_period_id, "A")
    assert getattr(raised.value, "sqlstate", None) == "42501"

    async with as_user(session, roles.member):
      assert await next_voucher_number(session, roles.company_id, roles.fiscal_period_id, "A") == 1


class TestBAdminCannotSeizeOwnership:
  async def test_refuses_re_pointing_a_membership_row_to_another_user(self, session: AsyncSession) -> None:
    roles = await seed_with_roles(session)
    accomplice = await insert_user(session)
    async with as_user(session, roles.admin):
      async with refused(session) as refusal:
        await session.execute(
          text("UPDATE company_members SET user_id = :a WHERE company_id = :c AND user_id = :o"),
          {"a": accomplice, "c": roles.company_id, "o": roles.owner},
        )
    assert refusal.sqlstate == "42501"

  async def test_still_lets_the_owner_change_a_member_role(self, session: AsyncSession) -> None:
    roles = await seed_with_roles(session)
    async with as_user(session, roles.owner):
      rows = await returning(
        session, "UPDATE company_members SET role = 'admin' WHERE company_id = :c AND user_id = :m RETURNING role", c=roles.company_id, m=roles.member
      )
    assert rows[0]["role"] == "admin"

  # Since 20261012100800 the role CHECK itself lists only the grantable roles (23514); before, a trigger refused owner
  # with 42501.
  async def test_refuses_invitations_that_grant_owner_allows_admin_member_and_viewer(self, session: AsyncSession) -> None:
    roles = await seed_with_roles(session)
    token_hash = uuid4().hex
    invite = """
      INSERT INTO company_invitations (company_id, email, role, token_hash, invited_by, expires_at)
      VALUES (:c, :email, :role, :token, :admin, now() + interval '7 days') RETURNING role
    """
    async with as_user(session, roles.admin):
      async with refused(session) as refusal:
        await returning(session, invite, c=roles.company_id, email="x@example.com", role="owner", token=token_hash, admin=roles.admin)
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "company_invitations_role_check")
    for role in ("admin", "member", "viewer"):
      async with as_user(session, roles.admin):
        rows = await returning(session, invite, c=roles.company_id, email=f"{role}@example.com", role=role, token=f"{token_hash}-{role}", admin=roles.admin)
      assert rows == [{"role": role}]

  async def test_refuses_team_invitations_that_grant_owner_allows_admin_and_member(self, session: AsyncSession) -> None:
    founder = await insert_user(session)
    team_id = await scalar(session, "INSERT INTO teams (name, created_by) VALUES ('Byrå', :u) RETURNING id", u=founder)
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": team_id, "u": founder})
    team_admin = await insert_user(session)
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'admin')"), {"t": team_id, "u": team_admin})
    token_hash = uuid4().hex
    invite = """
      INSERT INTO team_invitations (team_id, email, role, token_hash, invited_by, expires_at)
      VALUES (:t, :email, :role, :token, :admin, now() + interval '7 days') RETURNING role
    """

    async with as_user(session, team_admin):
      async with refused(session) as refusal:
        await returning(session, invite, t=team_id, email="x@example.com", role="owner", token=token_hash, admin=team_admin)
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "team_invitations_role_check")
    for role in ("admin", "member"):
      async with as_user(session, team_admin):
        rows = await returning(session, invite, t=team_id, email=f"{role}@example.com", role=role, token=f"{token_hash}-{role}", admin=team_admin)
      assert rows == [{"role": role}]

  async def test_the_owner_invitation_trigger_is_gone_the_check_is_the_one_rule(self, session: AsyncSession) -> None:
    rows = await returning(
      session,
      """SELECT to_regprocedure('public.enforce_company_invitation_role()')::text AS fn,
                (SELECT count(*)::int FROM pg_trigger
                  WHERE tgrelid = 'public.company_invitations'::regclass
                    AND tgname = 'enforce_company_invitation_role') AS triggers""",
    )
    assert rows == [{"fn": None, "triggers": 0}]

  async def test_team_admin_cannot_promote_themselves_owner_can_first_owner_self_insert_still_works(self, session: AsyncSession) -> None:
    founder = await insert_user(session)
    team_id = await scalar(session, "INSERT INTO teams (name, created_by) VALUES ('Byrå', :u) RETURNING id", u=founder)
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": team_id, "u": founder})
    team_admin = await insert_user(session)
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'admin')"), {"t": team_id, "u": team_admin})

    promote = "UPDATE team_members SET role = 'owner' WHERE team_id = :t AND user_id = :u RETURNING role"
    async with as_user(session, team_admin):
      async with refused(session) as refusal:
        await returning(session, promote, t=team_id, u=team_admin)
    assert refusal.sqlstate == "42501"

    async with as_user(session, founder):
      rows = await returning(session, promote, t=team_id, u=team_admin)
    assert rows[0]["role"] == "owner"

    # The very first owner of a fresh team is self-inserted by ensure_user_team (create_team_with_owner was dropped in
    # 20261012100300).
    newcomer = await insert_user(session)
    async with as_user(session, newcomer):
      new_team = await ensure_user_team(session, newcomer)
      mine = await returning(session, "SELECT role FROM team_members WHERE team_id = :t AND user_id = :u", t=new_team, u=newcomer)
    assert mine[0]["role"] == "owner"

  async def test_companies_admin_cannot_archive_or_re_team_owner_can_only_attach_own_team(self, session: AsyncSession) -> None:
    roles = await seed_with_roles(session)
    foreign_team = await scalar(session, "INSERT INTO teams (name, created_by) VALUES ('Other byrå', :u) RETURNING id", u=await insert_user(session))

    async with as_user(session, roles.admin):
      async with refused(session) as archive:
        await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": roles.company_id})
    assert archive.sqlstate == "42501"
    async with as_user(session, roles.admin):
      async with refused(session) as re_team:
        await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"t": foreign_team, "c": roles.company_id})
    assert re_team.sqlstate == "42501"
    async with as_user(session, roles.owner):
      async with refused(session) as foreign:
        await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"t": foreign_team, "c": roles.company_id})
    assert foreign.sqlstate == "42501"

    own_team = await scalar(session, "INSERT INTO teams (name, created_by) VALUES ('Egen', :u) RETURNING id", u=roles.owner)
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": own_team, "u": roles.owner})
    async with as_user(session, roles.owner):
      rows = await returning(session, "UPDATE companies SET team_id = :t WHERE id = :c RETURNING team_id", t=own_team, c=roles.company_id)
    assert rows[0]["team_id"] == own_team


INSERT_HEADER = """
  INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
  VALUES (:u, :c, :fp, :n, 'A', '2026-06-01', :d, 'manual', :status) RETURNING id
"""


class TestCPostingIntegrityForDirectStatements:
  # Accounted's 'refuses a direct posted header insert, accepts a draft' is split: the refusal is role-gated (strict
  # xfail), the draft acceptance runs.
  @ROLE_GATED
  async def test_refuses_a_direct_posted_header_insert(self, session: AsyncSession) -> None:
    roles = await seed_with_roles(session)
    async with as_user(session, roles.member):
      async with refused(session) as refusal:
        await returning(session, INSERT_HEADER, u=roles.member, c=roles.company_id, fp=roles.fiscal_period_id, n=4711, d="direct", status="posted")
    assert refusal.sqlstate == "42501"

  async def test_accepts_a_direct_draft_header_insert(self, session: AsyncSession) -> None:
    roles = await seed_with_roles(session)
    async with as_user(session, roles.member):
      rows = await returning(session, INSERT_HEADER, u=roles.member, c=roles.company_id, fp=roles.fiscal_period_id, n=0, d="draft", status="draft")
    assert len(rows) == 1

  @ROLE_GATED
  async def test_refuses_adding_lines_to_a_posted_verifikat_from_a_user_session(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    posted = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    async with as_user(session, seeded.user_id):
      async with refused(session) as refusal:
        await session.execute(
          text("INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:je, '1930', 500, 0)"),
          {"je": posted},
        )
    assert refusal.sqlstate == "42501"

  @ROLE_GATED
  async def test_refuses_posting_a_draft_with_a_voucher_number_the_sequence_never_issued(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    draft = await insert_draft_journal_entry(session, seeded, voucher_number=999)
    await insert_balanced_lines(session, draft)
    async with as_user(session, seeded.user_id):
      async with refused(session) as refusal:
        await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": draft})
    assert refusal.sqlstate == "42501"

  async def test_keeps_the_engine_reversal_shape_sequence_issued_number_lines_while_draft_then_post(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    async with as_user(session, seeded.user_id):
      number = await next_voucher_number(session, seeded.company_id, seeded.fiscal_period_id, "A")
      rows = await returning(session, INSERT_HEADER, u=seeded.user_id, c=seeded.company_id, fp=seeded.fiscal_period_id, n=number, d="reversal", status="draft")
      entry_id = rows[0]["id"]
      await session.execute(
        text("""
          INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount)
          VALUES (:id, '1930', 100, 0), (:id, '3001', 0, 100)
        """),
        {"id": entry_id},
      )
      posted = await returning(session, "UPDATE journal_entries SET status = 'posted' WHERE id = :id RETURNING status", id=entry_id)
    assert posted[0]["status"] == "posted"

  async def test_commit_journal_entry_still_posts_drafts_for_members(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    draft = await insert_draft_journal_entry(session, seeded)
    await insert_balanced_lines(session, draft)
    async with as_user(session, seeded.user_id):
      result = await commit_journal_entry(session, seeded.company_id, draft)
    assert int(result["voucher_number"]) > 0


class TestDDocumentRpcs:
  async def test_create_document_version_refuses_viewers_and_foreign_storage_paths(self, session: AsyncSession) -> None:
    roles = await seed_with_roles(session)
    doc_id = await scalar(
      session,
      """
      INSERT INTO document_attachments
        (user_id, company_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash, version, is_current_version, uploaded_by)
      VALUES (:o, :c, :path, 'faktura.pdf', 10, 'application/pdf', repeat('a', 64), 1, true, :o)
      RETURNING id
      """,
      o=roles.owner,
      c=roles.company_id,
      path=f"documents/{roles.company_id}/{roles.owner}/1.pdf",
    )

    async with as_user(session, roles.viewer):
      with pytest.raises(Exception) as viewer:
        await create_document_version(
          session, roles.viewer, doc_id, f"documents/{roles.company_id}/{roles.viewer}/2.pdf", "v2.pdf", 11, "application/pdf", "b" * 64
        )
    assert getattr(viewer.value, "sqlstate", None) == "42501"

    async with as_user(session, roles.member):
      with pytest.raises(Exception) as foreign:
        await create_document_version(session, roles.member, doc_id, f"documents/{uuid4()}/x/2.pdf", "v2.pdf", 11, "application/pdf", "c" * 64)
    assert getattr(foreign.value, "sqlstate", None) == "42501"

    async with as_user(session, roles.member):
      assert await create_document_version(
        session, roles.member, doc_id, f"documents/{roles.company_id}/{roles.member}/2.pdf", "v2.pdf", 11, "application/pdf", "d" * 64
      )

  async def test_tightens_the_leftover_grants_seed_asset_categories_is_gone(self, session: AsyncSession) -> None:
    # The last assertion of Accounted's 'tightens the leftover grants'; its anon/authenticated EXECUTE assertions are
    # dropped under PLAN 4.1 step 4 (Fortknox has no such roles and no function grants).
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = 'seed_asset_categories'") == 0
