"""Port of src/extensions/general/invoice-inbox/__tests__/inbox-address-routes.test.ts (15 cases): the inbox address after
a rename (crm#1334, crm#1209). The address read says whether it still carries the company's name and lists the earlier
addresses that still receive; POST /inbox/rotate with keep_previous mints one with the current name, while a bare POST
rotates (every old address stops); POST /inbox/previous/stop stops one earlier address.

The TS queued Supabase answers; here the addresses are rows, the RPCs are the ported ones, and the caller's role is the
test user's real membership row."""

import re
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.settings import settings
from api.tests.banking.conftest import refuse
from api.tests.fixtures.pg import as_user
from api.tests.purchasing.conftest import set_role
from api.tests.purchasing.inbox_harness import body_of, make_ctx, make_request, route
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DOMAIN = "in.example.test"
KEEP = b'{"keep_previous":true}'


@pytest.fixture(autouse=True)
def inbound_domain(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", DOMAIN)


async def call(session: AsyncSession, company: UUID, user: User, method: str, path: str, raw: bytes | None = None) -> Any:
  ctx, _, _ = make_ctx(session, company, user.id)
  async with as_user(session, user.id, company):
    return await route(method, path)(make_request(method, path, raw=raw), ctx)


async def addresses(session: AsyncSession, company: UUID) -> dict[str, str]:
  rows = await session.execute(text("SELECT local_part, status FROM company_inboxes WHERE company_id = :c"), {"c": company})
  return {row.local_part: row.status for row in rows}


async def add_previous(session: AsyncSession, company: UUID, local_part: str = "tidigare-ab-x7f2") -> str:
  await session.execute(
    text("INSERT INTO company_inboxes (company_id, local_part, slug_seed, status) VALUES (:c, :l, 'tidigare-ab', 'previous')"), {"c": company, "l": local_part}
  )
  return local_part


async def rename(session: AsyncSession, company: UUID, name: str) -> None:
  await session.execute(text("UPDATE companies SET name = :n WHERE id = :c"), {"n": name, "c": company})


async def active(session: AsyncSession, company: UUID) -> str:
  return next(part for part, status in (await addresses(session, company)).items() if status == "active")


class TestGetInboxAddress:
  async def test_answers_503_without_an_inbound_domain(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    # Python-only.
    monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "")
    assert (await call(session, company, user, "GET", "/inbox/address")).status_code == 503
    assert (await call(session, company, user, "POST", "/inbox/rotate")).status_code == 503

  async def test_says_the_address_no_longer_carries_a_renamed_company_name_and_lists_the_previous_addresses(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    local_part = await active(session, company)
    await add_previous(session, company)
    await rename(session, company, "Nytt Namn AB")
    response = await call(session, company, user, "GET", "/inbox/address")
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert (data["address"], data["local_part"], data["status"]) == (f"{local_part}@{DOMAIN}", local_part, "active")
    assert data["carries_company_name"] is False
    assert data["previous"] == [f"tidigare-ab-x7f2@{DOMAIN}"]

  async def test_says_the_address_carries_the_name_when_nothing_was_renamed(self, session: AsyncSession, company: UUID, user: User) -> None:
    data = body_of(await call(session, company, user, "GET", "/inbox/address"))["data"]
    assert (data["carries_company_name"], data["previous"]) == (True, [])

  async def test_still_answers_with_the_address_when_the_extra_reads_fail(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.supplier_invoices import inbox_address_routes, inbox_provisioning

    local_part = await active(session, company)
    real = inbox_address_routes.repository.fetch

    async def failing(s: Any, sql: str, params: Any = None) -> Any:
      if "'previous'" in sql or "FROM companies" in sql:
        return inbox_address_routes.repository.Fetched(rows=[], error={"message": "boom"})
      return await real(s, sql, params)

    assert inbox_provisioning.repository is inbox_address_routes.repository
    monkeypatch.setattr(inbox_address_routes.repository, "fetch", failing)
    response = await call(session, company, user, "GET", "/inbox/address")
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert (data["address"], data["carries_company_name"], data["previous"]) == (f"{local_part}@{DOMAIN}", None, None)

  async def test_returns_404_when_the_company_has_no_active_address(self, session: AsyncSession, company: UUID, user: User) -> None:
    await session.execute(text("UPDATE company_inboxes SET status = 'deprecated', deprecated_at = now() WHERE company_id = :c"), {"c": company})
    assert (await call(session, company, user, "GET", "/inbox/address")).status_code == 404


class TestRotateInbox:
  async def test_keep_previous_mints_an_address_with_the_current_name(self, session: AsyncSession, company: UUID, user: User) -> None:
    before = await active(session, company)
    await rename(session, company, "Nytt Namn AB")
    response = await call(session, company, user, "POST", "/inbox/rotate", KEEP)
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert re.fullmatch(r"nytt-namn-ab-[a-z0-9]+", data["local_part"])
    assert (data["address"], data["status"]) == (f"{data['local_part']}@{DOMAIN}", "active")
    assert await addresses(session, company) == {before: "previous", data["local_part"]: "active"}

  @pytest.mark.parametrize("raw", [b"", b"  \n", b"{}", b'{"keep_previous":false}'])
  async def test_without_a_body_still_rotates_as_the_workspace_and_the_create_button_call_it(
    self, session: AsyncSession, company: UUID, user: User, raw: bytes
  ) -> None:
    await set_role(session, company, user.id, "admin")
    before, previous = await active(session, company), await add_previous(session, company)
    response = await call(session, company, user, "POST", "/inbox/rotate", raw)
    assert response.status_code == 200
    after = body_of(response)["data"]["local_part"]
    # Every old address stops, the one a rename kept too.
    assert await addresses(session, company) == {before: "deprecated", previous: "deprecated", after: "active"}

  async def test_answers_409_when_the_address_already_carries_the_company_name(self, session: AsyncSession, company: UUID, user: User) -> None:
    before = await addresses(session, company)
    response = await call(session, company, user, "POST", "/inbox/rotate", KEEP)
    assert (response.status_code, body_of(response)) == (409, {"error": "Inkorgsadressen har redan bolagets namn."})
    assert await addresses(session, company) == before

  async def test_answers_404_when_there_is_no_address_to_rename(self, session: AsyncSession, company: UUID, user: User) -> None:
    await session.execute(text("UPDATE company_inboxes SET status = 'deprecated', deprecated_at = now() WHERE company_id = :c"), {"c": company})
    response = await call(session, company, user, "POST", "/inbox/rotate", KEEP)
    assert (response.status_code, body_of(response)) == (404, {"error": "Bolaget har ingen inkorgsadress att byta."})

  @pytest.mark.parametrize("raw", [KEEP, b""])
  async def test_refuses_members_below_admin_before_any_address_changes(self, session: AsyncSession, company: UUID, user: User, raw: bytes) -> None:
    await rename(session, company, "Nytt Namn AB")
    await set_role(session, company, user.id, "member")
    before = await addresses(session, company)
    response = await call(session, company, user, "POST", "/inbox/rotate", raw)
    assert (response.status_code, body_of(response)) == (403, {"error": "Behörighet saknas."})
    assert await addresses(session, company) == before

  @pytest.mark.parametrize("raw", [b"{not json", b'{"keep_previous":"yes"}', b'{"keep":true}', b"[]"])
  async def test_refuses_a_malformed_body_instead_of_rotating(self, session: AsyncSession, company: UUID, user: User, raw: bytes) -> None:
    before = await addresses(session, company)
    response = await call(session, company, user, "POST", "/inbox/rotate", raw)
    assert (response.status_code, body_of(response)) == (400, {"error": "Ogiltig begäran."})
    assert await addresses(session, company) == before


class TestStopPreviousInbox:
  async def stop(self, session: AsyncSession, company: UUID, user: User, raw: bytes) -> Any:
    return await call(session, company, user, "POST", "/inbox/previous/stop", raw)

  async def test_deprecates_the_previous_address_of_this_company_and_nothing_else(self, session: AsyncSession, company: UUID, user: User) -> None:
    current = await active(session, company)
    await add_previous(session, company)
    await add_previous(session, company, "aldre-ab-m4tz")
    response = await self.stop(session, company, user, b'{"address":"Tidigare-AB-x7f2@in.example.test"}')
    assert (response.status_code, body_of(response)) == (200, {"data": {"stopped": True}})
    # Only that one: the active address is never stopped here, and the row stays.
    assert await addresses(session, company) == {current: "active", "tidigare-ab-x7f2": "deprecated", "aldre-ab-m4tz": "previous"}
    stopped = await session.execute(text("SELECT deprecated_at FROM company_inboxes WHERE local_part = 'tidigare-ab-x7f2'"))
    assert stopped.scalar_one() is not None

  async def test_answers_404_when_the_address_is_not_one_of_the_companys_previous_addresses(self, session: AsyncSession, company: UUID, user: User) -> None:
    await set_role(session, company, user.id, "admin")
    other = await make_company(session, user, name="Annat AB")
    foreign = await add_previous(session, other, "annat-ab-x7f2")
    for local_part in (await active(session, company), foreign):
      response = await self.stop(session, company, user, f'{{"address":"{local_part}@{DOMAIN}"}}'.encode())
      assert (response.status_code, body_of(response)) == (404, {"error": "Adressen finns inte bland bolagets tidigare adresser."})
    assert (await addresses(session, other))[foreign] == "previous"

  async def test_refuses_members_below_admin_before_any_address_changes(self, session: AsyncSession, company: UUID, user: User) -> None:
    await set_role(session, company, user.id, "member")
    previous = await add_previous(session, company)
    assert (await self.stop(session, company, user, b'{"address":"tidigare-ab-x7f2@in.example.test"}')).status_code == 403
    assert (await addresses(session, company))[previous] == "previous"

  @pytest.mark.parametrize("raw", [b"{not json", b"{}", b'{"address":""}', b'{"address":"a@b","extra":1}'])
  async def test_refuses_a_malformed_body(self, session: AsyncSession, company: UUID, user: User, raw: bytes) -> None:
    before = await addresses(session, company)
    assert (await self.stop(session, company, user, raw)).status_code == 400
    assert await addresses(session, company) == before

  async def test_answers_500_without_detail_when_the_write_fails(self, session: AsyncSession, company: UUID, user: User) -> None:
    await add_previous(session, company)
    async with refuse(session, "company_inboxes", "UPDATE"):
      response = await self.stop(session, company, user, b'{"address":"tidigare-ab-x7f2@in.example.test"}')
    assert (response.status_code, body_of(response)) == (500, {"error": "Adressen kunde inte stängas."})
