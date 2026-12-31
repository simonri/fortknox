"""POST /bankid/link and /bankid/unlink, and the owner of a link flow (port of
src/extensions/general/tic/__tests__/bankid-unlink.test.ts)."""

from typing import Any

import pytest
import pytest_asyncio
from api.auth.bankid import decrypt_personal_number
from api.auth.identity import IdentityError
from api.company_lookup.tic.bankid_flow_cookie import BANKID_FLOW_COOKIE, BANKID_FLOW_ID_HEADER
from api.company_lookup.tic.bankid_flow_result import seal_bankid_result
from api.company_lookup.tic.tic_types import TICAPIError
from api.models.user import User
from api.tests.banking.enable_banking_harness import body_of
from api.tests.company_lookup.bankid_harness import ANNA, TEST_FLOW_ID, BankIdHarness, clears_flow, flow_headers, reissued_flow, route
from starlette.responses import Response

STARTED = {"sessionId": "s", "autoStartToken": "a", "qrStartToken": "q", "qrStartSecret": "s"}
SESSION_INVALID = {"error": "session_invalid", "message": "BankID session is not complete"}


@pytest_asyncio.fixture
async def me(bankid: BankIdHarness) -> User:
  user = await bankid.account("me@example.com", link=None, app_metadata={"has_password": True})
  bankid.sign_in(user)
  return user


async def link(bankid: BankIdHarness, user: User, **headers: str) -> Response:
  return await bankid.call("/bankid/link", headers={**flow_headers("link", user_id=user.id), **headers})


class TestRouteFlags:
  @pytest.mark.parametrize("path", ["/bankid/link", "/bankid/unlink"])
  def test_need_a_session_but_no_company(self, path: str) -> None:
    assert route("POST", path).skip_company_context is True
    assert route("POST", path).skip_auth is False


@pytest.mark.asyncio
class TestUnlink:
  async def test_answers_401_when_signed_out(self, bankid: BankIdHarness) -> None:
    assert (await bankid.call("/bankid/unlink")).status_code == 401

  async def test_removes_the_callers_link_and_keeps_the_other_metadata(self, bankid: BankIdHarness, user: User) -> None:
    mine = await bankid.account(app_metadata={"has_password": False, "provider": "email", "bankid_linked": True})
    await bankid.account("other@example.com", personal_number="198201022343")
    bankid.sign_in(mine)
    response = await bankid.call("/bankid/unlink")
    assert (response.status_code, body_of(response)) == (200, {"data": {"unlinked": True}})
    assert bankid.provider_calls("update_user") == [(mine.auth0_sub, {"app_metadata": {"has_password": False, "provider": "email", "bankid_linked": False}})]
    assert mine.id not in [row["user_id"] for row in await bankid.identities()]
    assert len(await bankid.identities()) == 1

  async def test_answers_500_and_leaves_the_metadata_when_the_delete_fails(self, bankid: BankIdHarness) -> None:
    await bankid.refuse("DELETE", "bankid_identities")
    bankid.sign_in(await bankid.account())
    response = await bankid.call("/bankid/unlink")
    assert (response.status_code, body_of(response)) == (500, {"error": "Failed to unlink BankID"})
    assert bankid.provider_calls("update_user") == []


@pytest.mark.asyncio
class TestStartALinkFlow:
  async def test_requires_a_signed_in_caller(self, bankid: BankIdHarness) -> None:
    assert (await bankid.call("/bankid/start", {"mode": "link"})).status_code == 401
    assert bankid.start.calls == []

  async def test_belongs_to_the_caller(self, bankid: BankIdHarness, me: User) -> None:
    bankid.start.answer = STARTED
    flow = reissued_flow(await bankid.call("/bankid/start", {"mode": "link"}))
    assert flow is not None
    assert (flow.mode, flow.user_id) == ("link", str(me.id))

  @pytest.mark.parametrize("mode", ["login", "signup"])
  async def test_login_and_signup_need_no_user(self, bankid: BankIdHarness, mode: str) -> None:
    bankid.start.answer = STARTED
    assert (await bankid.call("/bankid/start", {"mode": mode})).status_code == 200


@pytest.mark.asyncio
class TestLink:
  async def assert_refused(self, bankid: BankIdHarness, response: Response) -> None:
    assert (response.status_code, body_of(response)) == (400, SESSION_INVALID)
    assert bankid.collect.calls == bankid.provider_calls("update_user") == []
    assert await bankid.identities() == await bankid.spent() == []

  async def test_answers_401_when_signed_out(self, bankid: BankIdHarness) -> None:
    assert (await bankid.call("/bankid/link", headers=flow_headers("link"))).status_code == 401

  async def test_refuses_a_browser_with_no_flow(self, bankid: BankIdHarness, me: User) -> None:
    await self.assert_refused(bankid, await bankid.call("/bankid/link"))

  @pytest.mark.parametrize("mode", ["login", "signup"])
  async def test_refuses_a_session_opened_for_something_else(self, bankid: BankIdHarness, me: User, mode: Any) -> None:
    await self.assert_refused(bankid, await bankid.call("/bankid/link", headers=flow_headers(mode)))

  async def test_refuses_a_flow_another_user_opened(self, bankid: BankIdHarness, me: User, other_user: User) -> None:
    await self.assert_refused(bankid, await link(bankid, other_user))

  async def test_refuses_a_stale_tab(self, bankid: BankIdHarness, me: User) -> None:
    await self.assert_refused(bankid, await link(bankid, me, **{BANKID_FLOW_ID_HEADER: "stale-flow"}))

  async def test_refuses_a_forged_cookie(self, bankid: BankIdHarness, me: User) -> None:
    payload = flow_headers("link", user_id=me.id)["cookie"].split(".")[0]
    forged = {"cookie": f"{payload}.{'A' * 43}", BANKID_FLOW_ID_HEADER: TEST_FLOW_ID}
    assert forged["cookie"].startswith(f"{BANKID_FLOW_COOKIE}=")
    await self.assert_refused(bankid, await bankid.call("/bankid/link", headers=forged))

  async def test_refuses_to_link_twice_off_one_identification(self, bankid: BankIdHarness, me: User) -> None:
    await bankid.spend()
    response = await link(bankid, me)
    assert (response.status_code, body_of(response)) == (400, SESSION_INVALID)
    assert await bankid.identities() == bankid.provider_calls("update_user") == []
    assert clears_flow(response)

  @pytest.mark.parametrize("sealed", [True, False])
  async def test_links_the_signed_in_users_own_row_and_keeps_the_other_metadata(self, bankid: BankIdHarness, me: User, sealed: bool) -> None:
    """Accounted's bankid_identities_insert policy: a user inserts a row for themselves only."""
    if sealed:
      bankid.collect.answer = AssertionError("collect must not be called")
    headers = flow_headers("link", user_id=me.id, result=seal_bankid_result(ANNA) if sealed else None)
    response = await bankid.call("/bankid/link", headers=headers)
    assert (response.status_code, body_of(response)) == (200, {"data": {"linked": True}})
    assert len(bankid.collect.calls) == (0 if sealed else 1)
    (identity,) = await bankid.identities()
    assert identity["user_id"] == me.id
    assert identity["email_verified_at"] is not None
    assert decrypt_personal_number(identity["personal_number_enc"]) == ANNA["personalNumber"]
    assert bankid.provider_calls("update_user") == [(me.auth0_sub, {"app_metadata": {"has_password": True, "bankid_linked": True}})]
    assert await bankid.spent() == ["test-session"]
    assert clears_flow(response)

  async def test_is_done_already_when_the_link_is_the_callers(self, bankid: BankIdHarness) -> None:
    mine = await bankid.account()
    bankid.sign_in(mine)
    response = await link(bankid, mine)
    assert body_of(response) == {"data": {"linked": True, "alreadyLinked": True}}
    assert await bankid.spent() == []

  async def test_answers_409_when_the_personnummer_is_another_users(self, bankid: BankIdHarness, me: User) -> None:
    await bankid.account()
    response = await link(bankid, me)
    assert (response.status_code, body_of(response)["error"]) == (409, "already_linked")
    assert bankid.provider_calls("update_user") == []

  async def test_answers_500_when_the_row_cannot_be_written(self, bankid: BankIdHarness, me: User) -> None:
    await bankid.refuse("INSERT", "bankid_identities")
    response = await link(bankid, me)
    assert (response.status_code, body_of(response)) == (500, {"error": "Failed to link BankID"})
    assert bankid.provider_calls("update_user") == []

  async def test_never_replaces_metadata_it_could_not_read(self, bankid: BankIdHarness, me: User) -> None:
    bankid.idp.fail["get_user"] = IdentityError("down", status=500)
    assert (await link(bankid, me)).status_code == 200
    assert bankid.provider_calls("update_user") == []

  @pytest.mark.parametrize(("error", "status"), [(TICAPIError("bad gateway", 500), 502), (RuntimeError("boom"), 500)])
  async def test_keeps_the_flow_when_tic_fails(self, bankid: BankIdHarness, me: User, error: Exception, status: int) -> None:
    bankid.collect.answer = error
    response = await link(bankid, me)
    assert response.status_code == status
    assert not clears_flow(response)
