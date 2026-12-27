"""Port of tests/pg/skatteverket-tokens-own-row-writes.pg.test.ts (20261126131346_skatteverket_tokens_own_row_writes): a
Skatteverket connection is written only by the person who made it.

One company, its owner A and an admin B. Accounted's RLS refused B's session a write to A's row, a direct path to the table that
Fortknox does not have (one database role, no RLS): a signed-in member reaches it through the connect flow and /disconnect only.
So the session cases go through those two, and TestOneWritePath holds the rest of the API to them: only the token store writes
the table, no statement moves a row to another user, and only the listed modules call it.

The routing cases are Accounted's own: a company read refreshes, flags and clears a colleague's token on the owner's row, account
deletion clears the leaver's, and a member who leaves takes their connection out of the company's reads while the row is kept."""

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import api
import pytest
import pytest_asyncio
from api.auth.oauth_flow_binding import FLOW_INITIATOR_MISMATCH_MESSAGE
from api.common.account_erasure import anonymize_user_account
from api.skatteverket.auth_error import StoredTokenVersion
from api.skatteverket.resolve_auth import CompanyTokenUser, NoReadAuth, ReadAuth, find_company_token_user, resolve_user_read_auth
from api.skatteverket.token_store import SkatteverketTokens, delete_tokens, get_token_health, get_tokens, mark_needs_reconsent, store_tokens
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user
from api.tests.skatteverket.doors import Doors
from api.tests.skatteverket.test_oauth_callback import APP, Browser, html
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

ROOT = Path(api.__file__).parent
WRITES = re.compile(
  r"""
  (?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(?:public\.)?skatteverket_tokens\b
  | \b(?:insert|update|delete)\(\s*SkatteverketToken\b
  | (?<!class\ )\bSkatteverketToken\(
  """,
  re.IGNORECASE | re.VERBOSE,
)


def tokens(tag: str, refresh_count: int = 0) -> SkatteverketTokens:
  expires_at = round(datetime.now(UTC).timestamp() * 1000) + 3_600_000
  return SkatteverketTokens(f"{tag}-access", f"{tag}-refresh", expires_at, refresh_count, "momsdeklaration agd")


class Members:
  """The company of `doors` with no connection yet: its owner A and an admin B."""

  def __init__(self, doors: Doors, browser: Browser, b: UUID) -> None:
    self.doors, self.browser, self.session, self.company_id = doors, browser, doors.session, doors.company_id
    self.a, self.b = doors.world.user.id, b

  async def member(self, role: str) -> UUID:
    user_id = await insert_user(self.session)
    await insert_company_member(self.session, UUID(self.company_id), user_id, role)
    return user_id

  async def connect(self, user_id: UUID, *, flow_of: UUID | None = None) -> str:
    """`user_id`'s browser comes back from BankID, on the flow they (or `flow_of`) started; answers the page."""
    self.browser.user_id = str(user_id)
    state = await self.browser.flow(APP, user_id=str(flow_of or user_id))
    return html(await self.browser.visit(APP, state=state, code="code-1"))

  async def disconnect(self, user_id: UUID) -> None:
    assert await self.doors.call("POST", "/disconnect", user_id=user_id) == (200, {"success": True})

  async def store(self, user_id: UUID, tag: str, refresh_count: int = 0) -> str:
    return await store_tokens(self.session, user_id, tokens(tag, refresh_count), self.company_id)

  async def rows(self) -> dict[UUID, dict[str, Any]]:
    """The company's token rows as stored, by owner."""
    result = await self.session.execute(text("SELECT * FROM skatteverket_tokens WHERE company_id = :c"), {"c": self.company_id})
    return {row["user_id"]: dict(row) for row in result.mappings()}

  async def summary(self) -> dict[UUID, tuple[str, str, int]]:
    return {owner: (str(row["id"]), row["status"], row["refresh_count"]) for owner, row in (await self.rows()).items()}

  async def connected_first(self, user_id: UUID) -> None:
    """Date this connection before the others: rows of one test transaction share their now()."""
    await self.session.execute(text("UPDATE skatteverket_tokens SET created_at = now() - interval '1 hour' WHERE user_id = :u"), {"u": user_id})

  async def pick(self, prefer: UUID | None = None) -> CompanyTokenUser | None:
    return await find_company_token_user(self.session, self.company_id, prefer_user_id=str(prefer) if prefer else None)

  async def picked(self, prefer: UUID | None = None) -> UUID | None:
    found = await self.pick(prefer)
    return UUID(found.user_id) if found else None

  async def leaves(self, user_id: UUID) -> None:
    """What DELETE /company/members/{id} does: the membership goes, the token row stays."""
    await self.session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": self.company_id, "u": user_id})


@pytest_asyncio.fixture
async def members(doors: Doors, monkeypatch: pytest.MonkeyPatch) -> Members:
  await doors.session.execute(text("DELETE FROM skatteverket_tokens"))
  b = await insert_user(doors.session)
  await insert_company_member(doors.session, UUID(doors.company_id), b, "admin")
  return Members(doors, Browser(doors, monkeypatch), b)


class TestAMemberWritesOnlyTheirOwnConnection:
  async def test_b_cannot_store_a_connection_under_as_user_id(self, members: Members) -> None:
    assert FLOW_INITIATOR_MISMATCH_MESSAGE in await members.connect(members.b, flow_of=members.a)
    assert await members.rows() == {}

  async def test_connecting_as_b_neither_changes_nor_replaces_nor_takes_over_as_connection(self, members: Members) -> None:
    await members.store(members.a, "a")
    before = (await members.rows())[members.a]
    assert "Anslutningen lyckades" in await members.connect(members.b)
    after = await members.rows()
    assert set(after) == {members.a, members.b}
    assert after[members.a] == before

  async def test_b_cannot_put_their_own_session_on_as_row(self, members: Members) -> None:
    await members.store(members.a, "a")
    before = await members.rows()
    assert FLOW_INITIATOR_MISMATCH_MESSAGE in await members.connect(members.b, flow_of=members.a)
    assert await members.rows() == before

  async def test_b_cannot_delete_as_connection_and_the_owner_cannot_delete_bs(self, members: Members) -> None:
    a_connected = await members.store(members.a, "a")
    await members.disconnect(members.b)
    assert await members.summary() == {members.a: (a_connected, "active", 0)}
    await members.store(members.b, "b")
    await members.disconnect(members.a)
    assert set(await members.rows()) == {members.b}

  async def test_b_can_still_create_refresh_and_remove_their_own_connection(self, members: Members) -> None:
    a_connected = await members.store(members.a, "a")
    async with as_user(members.session, members.b, UUID(members.company_id)):
      await members.connect(members.b)
      assert (await members.summary())[members.b][1:] == ("active", 0)
      await members.store(members.b, "b-refreshed", 1)
      assert (await members.summary())[members.b][1:] == ("active", 1)
      await members.disconnect(members.b)
    assert await members.summary() == {members.a: (a_connected, "active", 0)}

  async def test_a_viewer_reaches_no_one_elses_connection(self, members: Members) -> None:
    viewer = await members.member("viewer")
    a_connected = await members.store(members.a, "a")
    assert FLOW_INITIATOR_MISMATCH_MESSAGE in await members.connect(viewer, flow_of=members.a)
    await members.disconnect(viewer)
    assert await members.summary() == {members.a: (a_connected, "active", 0)}


def _modules(pattern: re.Pattern[str]) -> set[str]:
  paths = (path.relative_to(ROOT) for path in ROOT.rglob("*.py"))
  return {str(path) for path in paths if path.parts[0] != "tests" and pattern.search((ROOT / path).read_text(encoding="utf-8"))}


class TestOneWritePath:
  async def test_only_the_token_store_writes_the_table_and_no_update_names_another_owner(self) -> None:
    assert _modules(WRITES) == {"skatteverket/token_store.py"}
    updates = re.findall(r"UPDATE\s+skatteverket_tokens\s+SET(.*?)WHERE", (ROOT / "skatteverket/token_store.py").read_text(encoding="utf-8"), re.DOTALL)
    assert updates
    assert not [columns for columns in updates if re.search(r"\b(?:user|company)_id\b", columns)]

  @pytest.mark.parametrize(
    ("write", "callers"),
    [
      # The person who came back from BankID; a refresh, on the row it read.
      ("store_tokens", {"oauth_callback", "api_client"}),
      # The caller's own; a token Skatteverket says is revoked, by its row id.
      ("delete_tokens", {"connect_routes", "api_client"}),
      # Background reads, on the row whose token was refused.
      ("mark_needs_reconsent", {"agi_kvittens_cron", "vat_kvittens_cron", "skattekonto_sync_cron", "post_connect_refresh"}),
    ],
  )
  async def test_who_calls_the_store(self, write: str, callers: set[str]) -> None:
    assert _modules(re.compile(rf"(?<!async def )\b{write}\(")) == {f"skatteverket/{name}.py" for name in callers}


class TestEveryPathTheApplicationWritesThrough:
  async def test_connect_a_second_member_a_colleagues_refresh_the_reconsent_flag_a_revoked_token_and_disconnect(self, members: Members) -> None:
    session, company_id, a, b = members.session, members.company_id, members.a, members.b
    a_connected = await members.store(a, "a")

    async with as_user(session, b, UUID(company_id)):
      # B has not connected: a company read in B's session runs on A's connection.
      found = await members.pick(b)
      assert found is not None
      assert (found.user_id, found.needs_reconsent) == (str(a), False)

      # That read refreshes A's token, stored back on the token owner's row.
      a_refreshed = await members.store(a, "a-refreshed", 1)
      assert a_refreshed != a_connected
      stored = await get_tokens(session, a, company_id)
      assert stored is not None
      assert (stored.row_id, stored.access_token, stored.refresh_count) == (a_refreshed, "a-refreshed-access", 1)

      # B connects too: B's own row; A's stays as it was.
      b_connected = await members.store(b, "b")
      assert await members.summary() == {a: (a_refreshed, "active", 1), b: (b_connected, "active", 0)}
      assert await members.picked(b) == b

      # A cron's terminal verdict on A's token flags A's row, by its version.
      await mark_needs_reconsent(session, a, company_id, "SESSION_EXPIRED", StoredTokenVersion(a_refreshed, 1))
      health = await get_token_health(session, a, company_id)
      assert health is not None
      assert (health["status"], health["last_error_code"]) == ("needs_reconsent", "SESSION_EXPIRED")

      # Skatteverket answers that A's token is revoked during a read B started: that stored token is cleared.
      await delete_tokens(session, a, company_id, a_refreshed)
      assert await members.summary() == {b: (b_connected, "active", 0)}

      await members.disconnect(b)
      assert await members.rows() == {}

  async def test_deleting_bs_account_clears_bs_connection_and_leaves_as(self, members: Members) -> None:
    a_connected = await members.store(members.a, "a")
    await members.store(members.b, "b")
    async with as_user(members.session, members.b, UUID(members.company_id)):
      await anonymize_user_account(members.session, members.b, caller_user_id=members.b)
    assert await members.summary() == {members.a: (a_connected, "active", 0)}


class TestAMemberWhoLeavesTheCompany:
  async def test_b_connects_and_leaves_and_reads_find_no_connection_while_the_row_is_kept(self, members: Members) -> None:
    b_connected = await members.store(members.b, "b")
    assert await members.picked(members.a) == members.b

    await members.leaves(members.b)

    async with as_user(members.session, members.a, UUID(members.company_id)):
      assert await members.pick(members.a) is None
    # A cron, with no user behind it.
    assert await members.pick() is None
    assert await resolve_user_read_auth(members.session, members.company_id) == NoReadAuth("no_token")
    # Nothing is deleted: the row is B's.
    assert await members.summary() == {members.b: (b_connected, "active", 0)}

  async def test_both_connected_and_b_leaves_reads_run_on_as_also_when_bs_id_is_passed(self, members: Members) -> None:
    await members.store(members.a, "a")
    await members.connected_first(members.a)
    await members.store(members.b, "b")
    assert await members.picked() == members.b

    await members.leaves(members.b)

    assert await members.picked() == members.a
    assert await members.picked(members.b) == members.a
    auth = await resolve_user_read_auth(members.session, members.company_id, user_id=str(members.b))
    assert isinstance(auth, ReadAuth)
    assert auth.token_user_id == str(members.a)
