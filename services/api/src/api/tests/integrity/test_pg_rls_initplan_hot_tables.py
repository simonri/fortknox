"""Port of tests/pg/rls-initplan-hot-tables.pg.test.ts: migration 20261027060817_rls_initplan_hot_tables, which wrapped
auth.uid() as (SELECT auth.uid()) in 30 policies of 14 tables without changing who reaches which row.

Fortknox has no RLS (PLAN 4.1 step 4), so the case that every rewritten policy has the initplan form and kept its command and
roles has no counterpart: the policies do not exist, which test_db_baseline.py asserts. The access cases run against
the application code that carries each policy (PLAN 4.2): the routes, api.companies.scoping's company_scope and the services
that check a role. No route updates an expense claim or deletes a notice dismissal, so those statements have no counterpart.
"""

from uuid import UUID, uuid4

import httpx
import pytest
from api.companies.scoping import company_scope
from api.idempotency.service import IdempotencyKeyInProgressError, check_idempotency_key
from api.invoices.reminders_overview import TURN_ON_OFFER_NOTICE_ID
from api.models.agent import NoticeDismissal
from api.models.user import User
from api.supplier_invoices.rpc_common import RpcRaise
from api.supplier_invoices.service import rotate_company_inbox
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, scalar, seed_company, set_active_company
from api.tests.purchasing.conftest import set_role
from api.tests.purchasing.test_expense_claim_routes import bookable
from api.tests.tenancy.conftest import make_company
from api.tests.tenancy.test_page_endpoints import role, set_enrichment
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REGISTER = {
  "description": "USB-hubb",
  "expense_date": "2026-08-25",
  "amount": 500,
  "vat_amount": 0,
  "expense_account": "5410",
  "claimant_name": "Ägare",
}

AS_OUTSIDER = {"X-Test-User": "other"}


async def member_with_role(session: AsyncSession, company_id: UUID, member_role: str) -> UUID:
  user_id = await insert_user(session)
  await insert_company_member(session, company_id, user_id, member_role)
  return user_id


async def names(session: AsyncSession, *user_ids: UUID) -> list[str | None]:
  return [await scalar(session, "SELECT full_name FROM profiles WHERE id = :u", u=user_id) for user_id in user_ids]


class TestAccessIsUnchanged:
  async def test_profiles_a_user_reads_and_updates_only_their_own_profile(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User
  ) -> None:
    mine, theirs = user.id, other_user.id
    await session.execute(text("UPDATE profiles SET full_name = 'Annan Person' WHERE id = :u"), {"u": theirs})
    # A body naming another user's profile changes the caller's own.
    assert (await client.post("/user/profile", json={"full_name": "Testa Testsson", "id": str(theirs)})).status_code == 200
    assert await names(session, mine, theirs) == ["Testa Testsson", "Annan Person"]
    # The /select-company page's decision answers the caller's own first name.
    for reader in (user, other_user):
      await set_enrichment(session, reader, [role("5591234567")])
    assert (await client.post("/select-company", json={})).json()["data"]["firstName"] == "Testa"
    assert (await client.post("/select-company", json={}, headers=AS_OUTSIDER)).json()["data"]["firstName"] == "Annan"

  async def test_user_preferences_a_user_reads_and_updates_only_their_own_row_and_cannot_insert_one_for_someone_else(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User
  ) -> None:
    mine, theirs = user.id, other_user.id
    hides = "SELECT hide_assistant_fab FROM user_preferences WHERE user_id = :u"
    await session.execute(text("INSERT INTO user_preferences (user_id, hide_assistant_fab) VALUES (:a, false), (:b, true)"), {"a": mine, "b": theirs})
    assert (await client.get("/user/preferences")).json()["data"]["hide_assistant_fab"] is False
    assert (await client.get("/user/preferences", headers=AS_OUTSIDER)).json()["data"]["hide_assistant_fab"] is True

    stranger = await insert_user(session)
    for someone_else in (theirs, stranger):
      await client.patch("/user/preferences", json={"hide_assistant_fab": False, "user_id": str(someone_else)})
    assert (await client.patch("/user/preferences", json={"hide_assistant_fab": False})).status_code == 200
    assert await scalar(session, hides, u=mine) is False
    assert await scalar(session, hides, u=theirs) is True
    assert await scalar(session, "SELECT count(*) FROM user_preferences WHERE user_id = :u", u=stranger) == 0

  async def test_notice_dismissals_own_rows_in_own_companies_only(self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User) -> None:
    owner = await seed_company(session)
    outsider = await seed_company(session)
    member, elsewhere = user.id, other_user.id
    await insert_company_member(session, owner.company_id, member, "member")
    await set_active_company(session, member, owner.company_id)
    await insert_company_member(session, outsider.company_id, elsewhere, "owner")
    await set_active_company(session, elsewhere, outsider.company_id)
    dismiss = text("INSERT INTO notice_dismissals (company_id, user_id, notice_id) VALUES (:c, :u, :n)")

    async def dismissed(headers: dict[str, str]) -> bool:
      answer: bool = (await client.get("/reminders/offer-dismissal", headers=headers)).json()["data"]["dismissed"]
      return answer

    # The owner's own dismissal is neither the member's nor another company's.
    await session.execute(dismiss, {"c": owner.company_id, "u": owner.user_id, "n": TURN_ON_OFFER_NOTICE_ID})
    assert await dismissed({}) is False
    await session.execute(dismiss, {"c": owner.company_id, "u": member, "n": TURN_ON_OFFER_NOTICE_ID})
    assert await dismissed({}) is True
    assert await dismissed(AS_OUTSIDER) is False

    async def visible(user_id: UUID) -> int:
      async with company_scope(session, user_id, owner.company_id):
        return len((await session.execute(select(NoticeDismissal.user_id).where(NoticeDismissal.company_id == owner.company_id))).all())

    assert await visible(member) == 2
    assert await visible(elsewhere) == 0

  @pytest.mark.needs_stub("src/app/api/notices/dismiss/route.ts:POST (agent.api.01)")
  async def test_notice_dismissals_are_written_for_the_caller_in_their_own_company(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    owner = await seed_company(session)
    outsider = await seed_company(session)
    caller = user.id
    await insert_company_member(session, owner.company_id, caller, "member")
    await set_active_company(session, caller, owner.company_id)
    body = {"notice_id": "o08-new"}
    assert (await client.post("/notices/dismiss", json=body)).status_code == 200
    # A body naming a colleague, or a company the caller is not in, dismisses nothing there.
    for foreign in ({"user_id": str(owner.user_id)}, {"company_id": str(outsider.company_id)}):
      await client.post("/notices/dismiss", json={**body, **foreign})
    rows = (await session.execute(text("SELECT company_id, user_id FROM notice_dismissals WHERE notice_id = 'o08-new'"))).all()
    assert [tuple(row) for row in rows] == [(owner.company_id, caller)]

  async def test_expense_claims_owners_and_members_write_viewers_and_other_companies_do_not(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User
  ) -> None:
    company_id = await make_company(session, user)
    await make_company(session, other_user)
    await bookable(session, company_id, user)
    caller, colleague = user.id, await member_with_role(session, company_id, "owner")
    count = "SELECT count(*) FROM expense_claims WHERE company_id = :c"

    async def become(member_role: str) -> None:
      # Only an owner changes a role, and the previous request left the session as the caller.
      async with as_user(session, colleague):
        await set_role(session, company_id, caller, member_role)

    registered: list[str] = []
    for member_role in ("owner", "member"):
      await become(member_role)
      res = await client.post("/expense-claims", json=REGISTER)
      assert res.status_code == 201, res.text
      registered.append(
        str(await scalar(session, "SELECT id FROM expense_claims WHERE company_id = :c AND NOT id = ANY(:seen)", c=company_id, seen=registered))
      )
    # A colleague's claim: the policy is about the company and the role, not who registered it.
    await session.execute(text("UPDATE expense_claims SET user_id = :u WHERE company_id = :c"), {"u": colleague, "c": company_id})

    await become("viewer")
    assert (await client.post("/expense-claims", json=REGISTER)).status_code == 403
    assert (await client.delete(f"/expense-claims/{registered[0]}")).status_code == 403
    await client.post("/expense-claims", json={**REGISTER, "company_id": str(company_id)}, headers=AS_OUTSIDER)
    assert (await client.delete(f"/expense-claims/{registered[0]}", headers=AS_OUTSIDER)).status_code == 404
    assert await scalar(session, count, c=company_id) == 2

    for member_role, claim_id in zip(("member", "owner"), registered, strict=True):
      await become(member_role)
      assert (await client.delete(f"/expense-claims/{claim_id}")).status_code == 200
    assert await scalar(session, count, c=company_id) == 0

  async def test_company_inboxes_only_owners_and_admins_update_the_address(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    admin = await member_with_role(session, owner.company_id, "admin")
    member = await member_with_role(session, owner.company_id, "member")
    outsider = await seed_company(session)

    async def active_address() -> str | None:
      address: str | None = await scalar(session, "SELECT max(local_part) FROM company_inboxes WHERE company_id = :c AND status = 'active'", c=owner.company_id)
      return address

    for user_id in (owner.user_id, admin):
      before = await active_address()
      async with as_user(session, user_id):
        rotated = await rotate_company_inbox(session, owner.company_id)
      assert await active_address() == rotated["local_part"] != before

    before = await active_address()
    for user_id in (member, outsider.user_id):
      async with as_user(session, user_id):
        with pytest.raises(RpcRaise) as raised:
          await rotate_company_inbox(session, owner.company_id)
      assert getattr(raised.value.orig, "sqlstate", None) == "42501"
    assert await active_address() == before

  async def test_idempotency_keys_a_user_sees_only_their_own_keys(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    key = str(uuid4())
    await session.execute(
      text("INSERT INTO idempotency_keys (user_id, company_id, key, request_hash, state) VALUES (:u, :c, :k, 'h', 'in_progress')"),
      {"u": a.user_id, "c": a.company_id, "k": key},
    )
    with pytest.raises(IdempotencyKeyInProgressError):
      await check_idempotency_key(session, a.user_id, a.company_id, key, "h")
    for company_id in (a.company_id, b.company_id):
      assert await check_idempotency_key(session, b.user_id, company_id, key, "h") is None
