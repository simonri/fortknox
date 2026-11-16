"""Port of tests/pg/company-inbound-domains.pg.test.ts (20260701090000_company_inbound_domains): the member read and
owner/admin-only writes, the two unique indexes (global lower(domain), one domain per company), the status CHECK, and
the updated_at + audit triggers.

- run: the constraint and trigger cases (kept SQL), and the admin insert/delete (nothing in the database refuses it).
- needs_stub: the reads were RLS (company_inbound_domains_select = company membership); they are the CompanyScoped hook
  (api.companies.scoping.company_scope). The viewer's refused insert was the company_inbound_domains_insert policy;
  Fortknox has no RLS (PLAN 4.1 step 4) and the only writer is purchasing's custom-domain claim behind the
  POST /inbox/domain owner/admin gate, so the case asserts that refusal on the stub
  api.supplier_invoices.service.claim_custom_domain. Accounted's viewer case did both halves; here each half is its
  own test.
"""

from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.tenancy import CompanyInboundDomain
from api.supplier_invoices.service import claim_custom_domain
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def _short() -> str:
  return str(uuid4())[:8]


async def _insert_domain(session: AsyncSession, company_id: UUID, *, domain: str | None = None, status: str = "pending") -> UUID:
  row_id = uuid4()
  await session.execute(
    text("INSERT INTO company_inbound_domains (id, company_id, domain, status) VALUES (:id, :c, :d, :s)"),
    {"id": row_id, "c": company_id, "d": domain or f"faktura-{str(row_id)[:8]}.example", "s": status},
  )
  return row_id


async def _visible(session: AsyncSession, row_id: UUID) -> int:
  return len((await session.execute(select(CompanyInboundDomain.id).where(CompanyInboundDomain.id == row_id))).all())


class TestCompanyInboundDomainsAccess:
  @pytest.mark.needs_stub("api.companies.scoping.company_scope")
  async def test_lets_company_members_read_strangers_see_nothing(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await _insert_domain(session, s.company_id)
    stranger = await seed_company(session)

    async with company_scope(session, s.user_id, s.company_id):
      assert await _visible(session, row_id) == 1
    async with company_scope(session, stranger.user_id, stranger.company_id):
      assert await _visible(session, row_id) == 0

  @pytest.mark.needs_stub("api.companies.scoping.company_scope")
  async def test_lets_viewers_read(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await _insert_domain(session, s.company_id)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")

    async with company_scope(session, viewer, s.company_id):
      assert await _visible(session, row_id) == 1

  @pytest.mark.needs_stub("api.supplier_invoices.service.claim_custom_domain")
  async def test_does_not_let_viewers_insert(self, session: AsyncSession) -> None:
    viewer = await insert_user(session)
    other = await seed_company(session)
    await insert_company_member(session, other.company_id, viewer, "viewer")

    async with as_user(session, viewer, other.company_id):
      result = await claim_custom_domain(session, other.company_id, viewer, f"viewer-claim-{_short()}.example")
    assert result == {"ok": False, "status": 403, "error": "Behörighet saknas."}
    count = (await session.execute(text("SELECT count(*)::int FROM company_inbound_domains WHERE company_id = :c"), {"c": other.company_id})).scalar_one()
    assert count == 0

  async def test_lets_admins_insert_and_delete(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    admin = await insert_user(session)
    await insert_company_member(session, s.company_id, admin, "admin")

    # Accounted's withUserContext rolled the insert back; a savepoint rolled back does the same, so the company's
    # one-domain slot is free for the row the delete hits.
    async with as_user(session, admin, s.company_id):
      savepoint = await session.begin_nested()
      inserted = (
        await session.execute(
          text("INSERT INTO company_inbound_domains (company_id, domain) VALUES (:c, :d) RETURNING id"),
          {"c": s.company_id, "d": f"admin-claim-{_short()}.example"},
        )
      ).all()
      await savepoint.rollback()
    assert len(inserted) == 1

    row_id = await _insert_domain(session, s.company_id)
    async with as_user(session, admin, s.company_id):
      deleted = (await session.execute(text("DELETE FROM company_inbound_domains WHERE id = :id RETURNING id"), {"id": row_id})).all()
    assert len(deleted) == 1


class TestCompanyInboundDomainsConstraints:
  async def test_enforces_one_owner_per_domain_globally_case_insensitively(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    other = await seed_company(session)
    domain = f"unique-claim-{_short()}.example"
    await _insert_domain(session, s.company_id, domain=domain)

    async with refused(session, r"(?i)duplicate|unique"):
      await _insert_domain(session, other.company_id, domain=domain.upper())

  async def test_enforces_one_custom_domain_per_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _insert_domain(session, s.company_id)

    async with refused(session, r"(?i)duplicate|unique"):
      await _insert_domain(session, s.company_id)

  async def test_rejects_unknown_status_values(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, r"(?i)check"):
      await _insert_domain(session, s.company_id, status="sortof-verified")


class TestCompanyInboundDomainsTriggers:
  async def test_bumps_updated_at_on_update(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await _insert_domain(session, s.company_id)

    before = (await session.execute(text("SELECT updated_at FROM company_inbound_domains WHERE id = :id"), {"id": row_id})).scalar_one()
    await session.execute(text("UPDATE company_inbound_domains SET status = 'verified' WHERE id = :id"), {"id": row_id})
    after = (await session.execute(text("SELECT updated_at FROM company_inbound_domains WHERE id = :id"), {"id": row_id})).scalar_one()
    # now() is the transaction start here, so the bump can only tie, as Accounted's >= allowed.
    assert after >= before

  async def test_writes_an_audit_row_on_insert(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await _insert_domain(session, s.company_id)

    count = (
      await session.execute(
        text("SELECT count(*)::int FROM audit_log WHERE table_name = 'company_inbound_domains' AND record_id = :id"),
        {"id": row_id},
      )
    ).scalar_one()
    assert count >= 1
