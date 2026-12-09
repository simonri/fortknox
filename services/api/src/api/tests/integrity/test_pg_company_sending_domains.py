"""Port of src/extensions/general/email/__tests__/company-sending-domains.pg.test.ts: company_sending_domains' defaults,
constraints, unique indexes, the tenant-write guard trigger (kept SQL) and its access rules.

- run: defaults, the status/local part/sender name/domain shape constraints, the unique indexes, the tenant guard
  (as the user: app.user_id set; trusted: no user, Accounted's service role and direct sessions), and the reads,
  which were RLS on membership and are the CompanyScoped hook (api.companies.scoping.company_scope).
- The owner/admin-only writes were the company_sending_domains insert/update/delete policies. Fortknox has no RLS
  (PLAN 4.1 step 4); the writers are channels' sending-domain services, so each case's refusal half is needs_stub on
  api.mail.service.{claim_sending_domain, update_sending_domain_settings, remove_sending_domain}, and its predicate half
  (api.companies.permissions.user_is_company_admin) and the owner's write run here. Accounted's "member cannot update
  or delete; owner can" and "member/outsider cannot insert" cases are each split that way.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.permissions import user_is_company_admin
from api.companies.scoping import company_scope
from api.mail import service as mail_service
from api.models.tenancy import CompanySendingDomain
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_user, refused
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class World:
  owner: UUID
  member: UUID
  outsider: UUID
  company: UUID
  other_company: UUID
  domain: str


async def _world(session: AsyncSession) -> World:
  w = World()
  w.owner, w.member, w.outsider = await insert_user(session), await insert_user(session), await insert_user(session)
  w.company = await insert_company(session, w.owner)
  w.other_company = await insert_company(session, w.outsider)
  await insert_company_member(session, w.company, w.owner, "owner")
  await insert_company_member(session, w.company, w.member, "member")
  await insert_company_member(session, w.other_company, w.outsider, "owner")
  w.domain = f"pg-real-{str(uuid4())[:8]}.example"
  await session.execute(text("INSERT INTO company_sending_domains (company_id, domain) VALUES (:c, :d)"), {"c": w.company, "d": w.domain})
  return w


async def _row(session: AsyncSession, company_id: UUID) -> Any:
  return (await session.execute(text("SELECT * FROM company_sending_domains WHERE company_id = :c"), {"c": company_id})).mappings().one()


async def _update(session: AsyncSession, company_id: UUID, assignments: str, **params: Any) -> int:
  result = await session.execute(text(f"UPDATE company_sending_domains SET {assignments} WHERE company_id = :c"), {"c": company_id, **params})
  return result.rowcount  # type: ignore[attr-defined]


async def test_defaults_to_pending_faktura_enabled(session: AsyncSession) -> None:
  w = await _world(session)
  row = await _row(session, w.company)
  assert (row["status"], row["sender_local_part"], row["sender_name"], row["enabled"]) == ("pending", "faktura", None, True)


async def test_members_of_the_company_can_read_the_row_outsiders_cannot(session: AsyncSession) -> None:
  w = await _world(session)
  query = select(CompanySendingDomain.domain).where(CompanySendingDomain.company_id == w.company)
  async with company_scope(session, w.member, w.company):
    assert len((await session.execute(query)).all()) == 1
  async with company_scope(session, w.outsider, w.other_company):
    assert len((await session.execute(query)).all()) == 0


class TestOwnerAdminWrites:
  async def test_a_plain_member_is_not_an_admin_the_owner_is_and_the_owners_update_lands(self, session: AsyncSession) -> None:
    w = await _world(session)
    assert await user_is_company_admin(session, w.company, w.member) is False
    assert await user_is_company_admin(session, w.company, w.owner) is True
    async with as_user(session, w.owner, w.company):
      assert await _update(session, w.company, "enabled = false") == 1

  @pytest.mark.needs_stub("api.mail.service.update_sending_domain_settings")
  @pytest.mark.needs_stub("api.mail.service.remove_sending_domain")
  async def test_a_plain_member_cannot_update_or_delete(self, session: AsyncSession) -> None:
    w = await _world(session)
    before = dict(await _row(session, w.company))
    async with as_user(session, w.member, w.company):
      await mail_service.update_sending_domain_settings(session, w.company, w.member, {"enabled": False})
      await mail_service.remove_sending_domain(session, w.company, w.member)
    assert dict(await _row(session, w.company)) == before

  async def test_the_insert_predicate_refuses_a_plain_member_and_an_outsider(self, session: AsyncSession) -> None:
    w = await _world(session)
    assert await user_is_company_admin(session, w.company, w.member) is False
    assert await user_is_company_admin(session, w.company, w.outsider) is False

  @pytest.mark.needs_stub("api.mail.service.claim_sending_domain")
  async def test_a_plain_member_cannot_insert_for_their_company_an_outsider_cannot_insert_for_someone_else(self, session: AsyncSession) -> None:
    w = await _world(session)
    for user_id, prefix in ((w.member, "member"), (w.outsider, "outsider")):
      async with as_user(session, user_id):
        await mail_service.claim_sending_domain(session, w.company, user_id, f"{prefix}-{w.domain}")
    count = (await session.execute(text("SELECT count(*) FROM company_sending_domains WHERE company_id = :c"), {"c": w.company})).scalar_one()
    assert count == 1


async def test_enforces_the_status_local_part_and_sender_name_constraints(session: AsyncSession) -> None:
  w = await _world(session)
  async with refused(session, "company_sending_domains_status_check"):
    await _update(session, w.company, "status = 'weird'")
  async with refused(session, "sender_local_part_check"):
    await _update(session, w.company, "sender_local_part = 'Not Valid'")
  async with refused(session, "sender_name_check"):
    await _update(session, w.company, "sender_name = ''")
  for bad in ("faktura.", "fak..tura", ".faktura"):
    async with refused(session, "sender_local_part_check"):
      await _update(session, w.company, "sender_local_part = :v", v=bad)
  assert await _update(session, w.company, "sender_local_part = 'fak.tura'") == 1


async def test_a_resend_domain_id_maps_to_at_most_one_row(session: AsyncSession) -> None:
  w = await _world(session)
  await _update(session, w.company, "resend_domain_id = 'rd_unique'")
  async with refused(session, "idx_company_sending_domains_resend_id"):
    await session.execute(
      text("INSERT INTO company_sending_domains (company_id, domain, resend_domain_id) VALUES (:c, :d, 'rd_unique')"),
      {"c": w.other_company, "d": f"other-{w.domain}"},
    )


async def test_rejects_a_malformed_or_non_lowercase_domain(session: AsyncSession) -> None:
  w = await _world(session)
  for bad in ("Not A Domain", "Upper.Example"):
    async with refused(session, "company_sending_domains_domain_shape"):
      await _update(session, w.company, "domain = :d", d=bad)


async def test_tenant_guard_an_owner_cannot_open_a_claim_as_verified_nor_touch_verification_state(session: AsyncSession) -> None:
  w = await _world(session)
  forger = await insert_user(session)
  forger_company = await insert_company(session, forger)
  await insert_company_member(session, forger_company, forger, "owner")
  forged = f"forged-{w.domain}"

  async with as_user(session, forger, forger_company):
    async with refused(session, "tenant claim starts as pending"):
      await session.execute(
        text("INSERT INTO company_sending_domains (company_id, domain, status) VALUES (:c, :d, 'verified')"), {"c": forger_company, "d": forged}
      )
    async with refused(session, "tenant claim starts as pending"):
      await session.execute(
        text("INSERT INTO company_sending_domains (company_id, domain, resend_domain_id) VALUES (:c, :d, 'rd_forged')"), {"c": forger_company, "d": forged}
      )
    status = (
      await session.execute(
        text("INSERT INTO company_sending_domains (company_id, domain) VALUES (:c, :d) RETURNING status"), {"c": forger_company, "d": forged}
      )
    ).scalar_one()
    assert status == "pending"

  async with as_user(session, w.owner, w.company):
    for assignment in ("status = 'verified'", "domain = 'other.example'", "resend_domain_id = 'rd_x'"):
      async with refused(session, "server-managed"):
        await _update(session, w.company, assignment)
    assert await _update(session, w.company, "sender_local_part = 'ekonomi', sender_name = 'Ekonomi', enabled = true") == 1


async def test_tenant_guard_a_company_id_change_passes_only_for_a_recorded_migration_reset_pair_state_unchanged(session: AsyncSession) -> None:
  # 20261018134300 (new at f55bc8614).
  moving_owner = await insert_user(session)
  source, replacement, unrelated = [await insert_company(session, moving_owner) for _ in range(3)]
  for company_id in (source, replacement, unrelated):
    await insert_company_member(session, company_id, moving_owner, "owner")
  moving_domain = f"moving-{uuid4().hex[:8]}.example"
  await session.execute(
    text(
      "INSERT INTO company_sending_domains (company_id, domain, status, resend_domain_id, verified_at) VALUES (:c, :d, 'verified', :rd, now())"
    ),
    {"c": source, "d": moving_domain, "rd": f"rd_{uuid4()}"},
  )

  # No reset recorded: an owner of both companies still cannot retarget.
  async with as_user(session, moving_owner, source):
    async with refused(session, "server-managed"):
      await _update(session, source, "company_id = :to", to=replacement)

  await session.execute(
    text(
      "INSERT INTO company_migration_resets (source_company_id, replacement_company_id, actor_id, reason, confirmation_snapshot, source_counts)"
      " VALUES (:s, :r, :a, 'pg-real guard pair for the sending-domain move', '{}'::jsonb, '{}'::jsonb)"
    ),
    {"s": source, "r": replacement, "a": moving_owner},
  )

  async with as_user(session, moving_owner, source):
    # The recorded pair, but to another company: refused.
    async with refused(session, "server-managed"):
      await _update(session, source, "company_id = :to", to=unrelated)
    # The recorded pair, but verification state changes along with it: refused.
    async with refused(session, "server-managed"):
      await _update(session, source, "company_id = :to, status = 'pending'", to=replacement)
    # The recorded pair with nothing else changed: admitted.
    moved = (
      await session.execute(
        text("UPDATE company_sending_domains SET company_id = :to WHERE company_id = :c RETURNING status"), {"to": replacement, "c": source}
      )
    ).all()
  assert [r.status for r in moved] == ["verified"]


async def test_tenant_guard_the_server_may_write_verification_state(session: AsyncSession) -> None:
  w = await _world(session)
  # Accounted's service role and direct sessions are both the server here: no app.user_id.
  assert await _update(session, w.company, "status = 'verified', resend_domain_id = 'rd_pg', verified_at = now(), last_checked_at = now()") == 1
  row = await _row(session, w.company)
  assert (row["status"], row["resend_domain_id"]) == ("verified", "rd_pg")
  assert await _update(session, w.company, "status = 'pending'") == 1


async def test_one_domain_per_company_and_a_domain_belongs_to_one_company(session: AsyncSession) -> None:
  w = await _world(session)
  insert = text("INSERT INTO company_sending_domains (company_id, domain) VALUES (:c, :d)")
  async with refused(session, "idx_company_sending_domains_company"):
    await session.execute(insert, {"c": w.company, "d": f"second-{w.domain}"})
  async with refused(session, "idx_company_sending_domains_domain"):
    await session.execute(insert, {"c": w.other_company, "d": w.domain})
  async with refused(session, "company_sending_domains_domain_shape"):
    await session.execute(insert, {"c": w.other_company, "d": w.domain.upper()})
