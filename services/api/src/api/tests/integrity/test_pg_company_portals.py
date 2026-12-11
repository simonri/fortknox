"""Port of tests/pg/company-portals.pg.test.ts (migration 20261021083000_company_portals): members read; writing members
add, change the link and remove; viewers and strangers do none of it; the URL CHECKs and the audit trail.

- run (4 cases): the unique supplier per company, the URL, key and vendor-name CHECKs, the audit_log rows and
  updated_at, as plain SQL.
- run (tenancy gate, 2 cases): the reads (members see the company's portals, a stranger none) and a stranger's
  update/delete of another company's portal were RLS; they are the CompanyScoped hook (company_scope), which leaves
  another company's rows out of ORM SELECT, UPDATE and DELETE.
- run (the kept trigger, 3 cases): a writing member's add/change/remove, a stranger's add and every write by a viewer
  go through aa_enforce_company_writer_role (caller_can_write_company), which Fortknox keeps for the end-user
  context. Accounted's DELETE policy made a viewer's delete match no row; the trigger refuses it (42501) instead, and
  the row stays either way.
- not ported (the halves that only RLS or a column grant held): the member's add in someone else's name (the INSERT
  policy's created_by = auth.uid()) and "lets a member change the link and nothing else" (the column grant on url).
  Fortknox has no client database role (PLAN 4.1 step 4, DECISIONS platform.tests.01); documents' portal service
  (src/lib/inkorg/portal-service.ts, documents.api.07) writes created_by from the caller and updates url only, and
  FOLLOWUPS hands it those scenarios.
"""

from uuid import UUID

import pytest
from api.companies.scoping import company_scope
from api.models.tenancy import CompanyPortal
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, scalar, seed_company, step
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TELIA_URL = "https://minasidor.telia.se/foretag"

INSERT_PORTAL = """
  INSERT INTO company_portals (company_id, counterparty_key, vendor_name, url, created_by)
  VALUES (:c, :key, :vendor, :url, :by)
  RETURNING id
"""


async def insert_portal(
  session: AsyncSession, company_id: UUID, user_id: UUID, *, key: str = "telia sverige", vendor: str = "Telia", url: str = TELIA_URL
) -> UUID:
  return await scalar(session, INSERT_PORTAL, c=company_id, key=key, vendor=vendor, url=url, by=user_id)


async def url_of(session: AsyncSession, portal_id: UUID) -> list[str]:
  return [r[0] for r in await session.execute(text("SELECT url FROM company_portals WHERE id = :id"), {"id": portal_id})]


class TestCompanyPortalsAccess:
  async def test_lets_company_members_read_strangers_see_nothing(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_portal(session, s.company_id, s.user_id)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")
    stranger = await seed_company(session)

    async def read(user_id: UUID, company_id: UUID) -> list[tuple[str, str]]:
      async with company_scope(session, user_id, company_id):
        rows = (await session.execute(select(CompanyPortal.vendor_name, CompanyPortal.url))).all()
      return [(r.vendor_name, r.url) for r in rows]

    assert await read(s.user_id, s.company_id) == [("Telia", TELIA_URL)]
    assert await read(viewer, s.company_id) == [("Telia", TELIA_URL)]
    assert await read(stranger.user_id, stranger.company_id) == []

  async def test_lets_a_writing_member_add_a_portal_in_their_own_name_change_its_link_and_remove_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    member = await insert_user(session)
    await insert_company_member(session, s.company_id, member, "member")

    async with company_scope(session, member, s.company_id):
      portal_id = await insert_portal(session, s.company_id, member)
      changed = (
        await session.execute(
          update(CompanyPortal).where(CompanyPortal.id == portal_id).values(url="https://www.telia.se/foretag").returning(CompanyPortal.url)
        )
      ).all()
      assert [r.url for r in changed] == ["https://www.telia.se/foretag"]
      removed = await session.execute(delete(CompanyPortal).where(CompanyPortal.id == portal_id))
      assert removed.rowcount == 1  # type: ignore[attr-defined]
      left = (await session.execute(select(CompanyPortal.id))).all()
    assert left == []

  async def test_refuses_a_strangers_add(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    stranger = await insert_user(session)
    async with as_user(session, stranger, s.company_id):
      async with refused(session, "row-level security") as refusal:
        await insert_portal(session, s.company_id, stranger)
    assert refusal.sqlstate == "42501"

  async def test_refuses_every_write_by_a_viewer(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    portal_id = await insert_portal(session, s.company_id, s.user_id)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")

    async with as_user(session, viewer, s.company_id):
      async with refused(session, "row-level security"):
        await insert_portal(session, s.company_id, viewer, key="ellevio", vendor="Ellevio", url="https://www.ellevio.se")
      async with refused(session, "row-level security"):
        await session.execute(text("UPDATE company_portals SET url = 'https://evil.example.se' WHERE id = :id"), {"id": portal_id})
      async with refused(session, "row-level security"):
        await session.execute(text("DELETE FROM company_portals WHERE id = :id"), {"id": portal_id})

    assert await url_of(session, portal_id) == [TELIA_URL]

  async def test_never_lets_a_stranger_change_or_remove_another_companys_portal(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    portal_id = await insert_portal(session, s.company_id, s.user_id)
    other = await seed_company(session)

    async with company_scope(session, other.user_id, other.company_id):
      changed = await session.execute(update(CompanyPortal).where(CompanyPortal.id == portal_id).values(url="https://evil.example.se"))
      removed = await session.execute(delete(CompanyPortal).where(CompanyPortal.id == portal_id))
    assert (changed.rowcount, removed.rowcount) == (0, 0)  # type: ignore[attr-defined]
    assert await url_of(session, portal_id) == [TELIA_URL]


class TestCompanyPortalsConstraintsAndAudit:
  async def test_keeps_one_portal_per_supplier_and_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_portal(session, s.company_id, s.user_id)
    async with refused(session) as refusal:
      await insert_portal(session, s.company_id, s.user_id, url="https://www.telia.se")
    assert refusal.constraint == "company_portals_counterparty_key"
    other = await seed_company(session)
    assert isinstance(await insert_portal(session, other.company_id, other.user_id), UUID)

  async def test_stores_only_an_https_link_with_a_dotted_host_no_userinfo_no_query_string_and_no_whitespace(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    for i, url in enumerate(
      [
        "http://minasidor.telia.se",
        "javascript:alert(1)",
        "https://user:pass@minasidor.telia.se",
        "https://localhost/fakturor",
        "https://minasidor.telia.se/foretag?session=abc",
        "https://minasidor.telia.se/a b",
        f"https://minasidor.telia.se/{'a' * 2048}",
      ]
    ):
      async with refused(session) as refusal:
        await insert_portal(session, s.company_id, s.user_id, key=f"leverantor {i}", url=url)
      assert refusal.constraint == "company_portals_url_check", url
    # A fragment may carry a question mark: it never reaches the server.
    assert isinstance(await insert_portal(session, s.company_id, s.user_id, key="microsoft", url="https://admin.microsoft.com/#/billing?view=invoices"), UUID)

  async def test_refuses_a_key_too_short_to_name_anyone_and_a_supplier_name_too_long_for_the_view(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    for key, vendor, constraint in [
      ("ab", "Telia", "company_portals_counterparty_key_check"),
      ("lang leverantor", "x" * 81, "company_portals_vendor_name_check"),
      ("tom leverantor", "   ", "company_portals_vendor_name_check"),
    ]:
      async with refused(session) as refusal:
        await insert_portal(session, s.company_id, s.user_id, key=key, vendor=vendor)
      assert refusal.constraint == constraint

  async def test_writes_every_change_to_audit_log_with_the_company_and_keeps_updated_at_current(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    portal_id = await insert_portal(session, s.company_id, s.user_id)
    before = await scalar(session, "SELECT updated_at FROM company_portals WHERE id = :id", id=portal_id)
    await step(session, text("UPDATE company_portals SET url = 'https://www.telia.se/foretag' WHERE id = :id"), {"id": portal_id})
    after = await scalar(session, "SELECT updated_at FROM company_portals WHERE id = :id", id=portal_id)
    assert after >= before
    await step(session, text("DELETE FROM company_portals WHERE id = :id"), {"id": portal_id})

    rows = await session.execute(
      text("""
        SELECT action, company_id FROM audit_log
         WHERE table_name = 'company_portals' AND record_id = :id
         ORDER BY created_at, xmin::text::bigint
      """),
      {"id": portal_id},
    )
    assert [(r.action, r.company_id) for r in rows] == [("INSERT", s.company_id), ("UPDATE", s.company_id), ("DELETE", s.company_id)]
