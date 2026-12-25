"""Accounted's src/app/api/user/preferences/__tests__/route.test.ts and ui-state/__tests__/route.test.ts against
api.users.endpoints, over the real app, database and Redis.

The TS mocked requireAuth and the Supabase upsert; here the app's auth dependency is overridden with the test user
(401 by overriding it with None), the rows are real user_preferences rows, and an upsert failure is a database
error raised from the write. The signed timeout cookie Accounted cleared on an auto_logout change is the Redis slot
of api.auth.session_timeout (DECISIONS 2026-11-15).
"""

from collections.abc import AsyncIterator
from typing import Any, get_args

import httpx
import pytest
import pytest_asyncio
from api.auth.identity import InMemoryIdentityProvider
from api.auth.session_timeout import session_timeout_store
from api.common.route_context import request_user
from api.companies.start_page import START_PAGE_IDS, START_PAGES, StartPageId, stored_start_pages
from api.models.user import User
from api.onboarding.service import SKIPPABLE_SETUP_STEPS, SkippableSetupStep
from api.users import endpoints
from api.web_shell.service import NAV_FAVORITES_CAP
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def anon(app: FastAPI) -> AsyncIterator[None]:
  previous = app.dependency_overrides[request_user]
  app.dependency_overrides[request_user] = lambda: None
  yield
  app.dependency_overrides[request_user] = previous


@pytest.fixture(autouse=True)
def _provider(idp: InMemoryIdentityProvider, hosted: pytest.MonkeyPatch) -> None:
  """Every user here is factor-less, so require_auth lets the AAL1 session through."""


async def prefs(session: AsyncSession, user: User) -> Any:
  return (
    await session.execute(text("SELECT hide_assistant_fab, auto_logout, ui_state FROM user_preferences WHERE user_id = :u"), {"u": user.id})
  ).one_or_none()


async def seed(session: AsyncSession, user: User, **values: Any) -> None:
  from sqlalchemy import bindparam
  from sqlalchemy.dialects.postgresql import JSONB

  if "ui_state" in values:
    statement = text("INSERT INTO user_preferences (user_id, ui_state) VALUES (:u, :ui_state)").bindparams(bindparam("ui_state", type_=JSONB))
    await session.execute(statement, {"u": user.id, "ui_state": values["ui_state"]})
  else:
    cols = ", ".join(values)
    await session.execute(text(f"INSERT INTO user_preferences (user_id, {cols}) VALUES (:u, {', '.join(':' + c for c in values)})"), {"u": user.id, **values})


@pytest.fixture
def failing_upsert(monkeypatch: pytest.MonkeyPatch) -> None:
  async def boom(session: AsyncSession, user_id: Any, values: dict[str, Any]) -> None:
    raise RuntimeError("boom")

  monkeypatch.setattr(endpoints, "_upsert_preferences", boom)


# ── preferences ──────────────────────────────────────────────────────────────────────────────────────────────


class TestGetPreferences:
  async def test_returns_401_when_unauthenticated(self, client: httpx.AsyncClient, anon: None) -> None:
    assert (await client.get("/user/preferences")).status_code == 401

  async def test_returns_the_stored_preferences(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await seed(session, user, hide_assistant_fab=True, auto_logout=True)
    res = await client.get("/user/preferences")
    assert res.status_code == 200
    assert res.json()["data"] == {"hide_assistant_fab": True, "auto_logout": True, "support_fab_hidden": False, "start_page": {}}

  async def test_defaults_to_false_when_no_preferences_row_exists(self, client: httpx.AsyncClient) -> None:
    res = await client.get("/user/preferences")
    assert res.json()["data"] == {"hide_assistant_fab": False, "auto_logout": False, "support_fab_hidden": False, "start_page": {}}

  async def test_reads_the_support_button_choice_out_of_the_ui_state_apart_from_the_assistant_one(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    await seed(session, user, ui_state={"support_fab_hidden": True})
    await session.execute(text("UPDATE user_preferences SET hide_assistant_fab = true WHERE user_id = :u"), {"u": user.id})
    data = (await client.get("/user/preferences")).json()["data"]
    assert data == {"hide_assistant_fab": True, "auto_logout": False, "support_fab_hidden": True, "start_page": {}}
    await session.execute(text("UPDATE user_preferences SET ui_state = '{}'::jsonb WHERE user_id = :u"), {"u": user.id})
    assert (await client.get("/user/preferences")).json()["data"]["support_fab_hidden"] is False

  async def test_reads_the_start_page_per_company_out_of_the_ui_state_dropping_what_it_does_not_know(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    await seed(
      session,
      user,
      ui_state={"start_page": {"11111111-1111-4111-8111-111111111111": "bookkeeping", "22222222-2222-4222-8222-222222222222": "payroll"}},
    )
    data = (await client.get("/user/preferences")).json()["data"]
    assert data["start_page"] == {"11111111-1111-4111-8111-111111111111": "bookkeeping"}


class TestPatchPreferences:
  async def test_returns_401_when_unauthenticated(self, client: httpx.AsyncClient, anon: None) -> None:
    assert (await client.patch("/user/preferences", json={"hide_assistant_fab": True})).status_code == 401

  async def test_rejects_an_invalid_body_with_400(self, client: httpx.AsyncClient) -> None:
    assert (await client.patch("/user/preferences", json={"hide_assistant_fab": "yes"})).status_code == 400

  async def test_rejects_unknown_keys_with_400(self, client: httpx.AsyncClient) -> None:
    assert (await client.patch("/user/preferences", json={"hide_assistant_fab": True, "locale": "en"})).status_code == 400

  async def test_upserts_the_preference_for_the_authenticated_user(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    res = await client.patch("/user/preferences", json={"hide_assistant_fab": True})
    assert res.status_code == 200
    assert res.json()["data"] == {"hide_assistant_fab": True}
    row = await prefs(session, user)
    assert (row.hide_assistant_fab, row.auto_logout) == (True, False)

  async def test_writes_a_multi_field_request_as_one_atomic_upsert(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await seed(session, user, hide_assistant_fab=False, auto_logout=True)
    res = await client.patch("/user/preferences", json={"hide_assistant_fab": True, "auto_logout": False})
    assert res.status_code == 200
    row = await prefs(session, user)
    assert (row.hide_assistant_fab, row.auto_logout) == (True, False)

  async def test_rejects_an_empty_body_with_400(self, client: httpx.AsyncClient) -> None:
    assert (await client.patch("/user/preferences", json={})).status_code == 400

  async def test_upserts_auto_logout_and_resets_the_session_timeout_state(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await session_timeout_store.set(str(user.id), "sess-1", "cached-state")
    res = await client.patch("/user/preferences", json={"auto_logout": True})
    assert res.status_code == 200
    assert res.json()["data"] == {"auto_logout": True}
    assert (await prefs(session, user)).auto_logout is True
    # The timeout state caches the opt-in; a change must clear it so the next request re-mints.
    assert await session_timeout_store.get(str(user.id), "sess-1") is None

  async def test_does_not_touch_the_session_timeout_state_for_unrelated_preferences(self, client: httpx.AsyncClient, user: User) -> None:
    await session_timeout_store.set(str(user.id), "sess-1", "cached-state")
    res = await client.patch("/user/preferences", json={"hide_assistant_fab": True})
    assert res.status_code == 200
    assert res.headers.get("set-cookie") is None
    assert await session_timeout_store.get(str(user.id), "sess-1") == "cached-state"
    await session_timeout_store.clear_user(str(user.id))

  async def test_returns_500_when_the_upsert_fails(self, client: httpx.AsyncClient, failing_upsert: None) -> None:
    assert (await client.patch("/user/preferences", json={"hide_assistant_fab": False})).status_code == 500


# ── ui-state ─────────────────────────────────────────────────────────────────────────────────────────────────


async def post(client: httpx.AsyncClient, body: Any) -> httpx.Response:
  return await client.post("/user/ui-state", json=body)


class TestUiState:
  async def test_returns_401_when_not_authenticated(self, client: httpx.AsyncClient, anon: None) -> None:
    assert (await post(client, {"create_mode": {"bookkeeping": "mall"}})).status_code == 401

  async def test_returns_400_on_unknown_keys(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"create_mode": {"bookkeeping": "mall"}, "evil": "x"})).status_code == 400

  async def test_returns_400_on_wrong_value_types(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"create_mode": {"bookkeeping": 42}})).status_code == 400

  async def test_returns_400_on_unknown_agent_panel_keys(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"agent_panel": {"mode": "docked", "evil": 1}})).status_code == 400

  async def test_returns_400_on_an_invalid_agent_panel_mode(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"agent_panel": {"mode": "popup"}})).status_code == 400

  async def test_returns_400_on_fractional_float_pixels(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"agent_panel": {"float": {"x": 10.5, "y": 0, "w": 400, "h": 500}}})).status_code == 400

  async def test_returns_400_on_an_incomplete_float_rect(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"agent_panel": {"float": {"x": 10, "y": 0, "w": 400}}})).status_code == 400

  async def test_merges_agent_panel_keys_instead_of_replacing_the_object(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await seed(session, user, ui_state={"agent_panel": {"mode": "docked", "dock_width": 620}})
    res = await post(client, {"agent_panel": {"mode": "floating"}})
    assert res.status_code == 200
    assert res.json()["data"]["ui_state"]["agent_panel"] == {"mode": "floating", "dock_width": 620}

  async def test_accepts_a_full_agent_panel_geometry_payload(self, client: httpx.AsyncClient) -> None:
    geometry = {"mode": "floating", "dock_width": 480, "float": {"x": 1200, "y": 300, "w": 420, "h": 640}}
    res = await post(client, {"agent_panel": geometry})
    assert res.status_code == 200
    assert res.json()["data"]["ui_state"]["agent_panel"] == geometry

  async def test_merges_the_patch_into_the_existing_ui_state(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await seed(session, user, ui_state={"create_mode": {"bookkeeping": "mall"}, "tx_columns": {"hidden": ["date"]}})
    res = await post(client, {"create_mode": {"invoices": "offert"}})
    assert res.status_code == 200
    assert res.json()["data"]["ui_state"] == {"create_mode": {"bookkeeping": "mall", "invoices": "offert"}, "tx_columns": {"hidden": ["date"]}}
    assert (await prefs(session, user)).ui_state == res.json()["data"]["ui_state"]

  async def test_handles_a_missing_preferences_row_first_write(self, client: httpx.AsyncClient) -> None:
    res = await post(client, {"tx_columns": {"hidden": ["account"]}})
    assert res.status_code == 200
    assert res.json()["data"]["ui_state"] == {"tx_columns": {"hidden": ["account"]}}

  async def test_returns_400_when_a_trial_expired_ack_key_is_not_a_company_uuid(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"trial_expired_ack": {"not-a-uuid": "2026-08-01T10:00:00.000Z"}})).status_code == 400

  async def test_returns_400_when_a_trial_expired_ack_value_is_not_an_iso_timestamp(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"trial_expired_ack": {"11111111-1111-4111-8111-111111111111": "yesterday"}})).status_code == 400

  @pytest.mark.parametrize("value", ["2020-02-30T00:00:00Z", "2021-02-29T00:00:00Z", "2026-04-31T10:00:00.000Z", "1900-02-29T00:00:00Z", "2026-12-31T10:00Z"])
  async def test_refuses_what_zods_datetime_refuses(self, client: httpx.AsyncClient, value: str) -> None:
    # Zod 4.6.7's datetime regex checks month lengths and leap years, and requires the seconds.
    assert (await post(client, {"trial_expired_ack": {"11111111-1111-4111-8111-111111111111": value}})).status_code == 400

  @pytest.mark.parametrize("value", ["2024-02-29T00:00:00Z", "2000-02-29T23:59:59.123Z", "2026-12-31T10:00:00Z"])
  async def test_accepts_real_calendar_dates(self, client: httpx.AsyncClient, value: str) -> None:
    assert (await post(client, {"trial_expired_ack": {"11111111-1111-4111-8111-111111111111": value}})).status_code == 200

  async def test_merges_trial_expired_ack_per_company(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    acked_at = "2026-08-01T10:00:00.000Z"
    await seed(session, user, ui_state={"trial_expired_ack": {"11111111-1111-4111-8111-111111111111": acked_at}})
    new_ack = "2026-08-19T09:00:00.000Z"
    res = await post(client, {"trial_expired_ack": {"22222222-2222-4222-8222-222222222222": new_ack}})
    assert res.status_code == 200
    assert res.json()["data"]["ui_state"]["trial_expired_ack"] == {
      "11111111-1111-4111-8111-111111111111": acked_at,
      "22222222-2222-4222-8222-222222222222": new_ack,
    }

  async def test_returns_500_when_the_upsert_fails(self, client: httpx.AsyncClient, failing_upsert: None) -> None:
    assert (await post(client, {"create_mode": {"bookkeeping": "mall"}})).status_code == 500

  async def test_accepts_the_retired_shell_and_nav_keys_without_storing_them(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await seed(session, user, ui_state={"tx_columns": {"hidden": ["date"]}})
    res = await post(client, {"shell": "v1", "nav_collapsed": True, "nav_folds": {"register": True}, "create_mode": {"bookkeeping": "mall"}})
    assert res.status_code == 200
    assert res.json()["data"]["ui_state"] == {"tx_columns": {"hidden": ["date"]}, "create_mode": {"bookkeeping": "mall"}}

  async def test_returns_200_for_a_lone_retired_key_and_leaves_the_bag_as_it_was(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await seed(session, user, ui_state={"tx_columns": {"hidden": ["date"]}})
    res = await post(client, {"shell": "v2"})
    assert res.status_code == 200
    assert res.json()["data"]["ui_state"] == {"tx_columns": {"hidden": ["date"]}}

  async def test_returns_400_on_an_unknown_shell_value(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"shell": "v3"})).status_code == 400

  async def test_stores_the_transaktioner_column_list_whole(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await seed(session, user, ui_state={"tx_columns": {"hidden": ["date"]}})
    res = await post(client, {"tx_columns": {"hidden": ["account"]}})
    assert res.status_code == 200
    assert res.json()["data"]["ui_state"]["tx_columns"] == {"hidden": ["account"]}

  async def test_returns_400_on_unknown_tx_columns_keys(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"tx_columns": {"order": ["date"]}})).status_code == 400


C1 = "11111111-1111-4111-8111-111111111111"
C2 = "22222222-2222-4222-8222-222222222222"


async def ui_state_after(client: httpx.AsyncClient, body: Any) -> dict[str, Any]:
  res = await post(client, body)
  assert res.status_code == 200, res.text
  return res.json()["data"]["ui_state"]


class TestUiStateAtTheF55bc8614Pin:
  """The keys ui-state gained at f55bc8614: Kom igång, Hem, the Discord card, the support button, Favoriter, the
  verifikat density and the Startsida."""

  async def test_merges_setup_skipped_per_company_and_replaces_that_company_list_whole(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    await seed(session, user, ui_state={"setup_skipped": {C1: ["claude"], C2: ["receipts"]}})
    state = await ui_state_after(client, {"setup_skipped": {C2: ["receipts", "skatteverket"]}})
    assert state["setup_skipped"] == {C1: ["claude"], C2: ["receipts", "skatteverket"]}

  async def test_returns_400_when_setup_skipped_names_a_step_that_cannot_be_skipped(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"setup_skipped": {C1: ["bank"]}})).status_code == 400

  async def test_returns_400_when_a_setup_skipped_key_is_not_a_company_uuid(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"setup_skipped": {"not-a-uuid": ["receipts"]}})).status_code == 400

  @pytest.mark.parametrize("key", ["first_thing_closed", "hem_questions_passed"])
  async def test_merges_the_per_company_timestamps(self, client: httpx.AsyncClient, session: AsyncSession, user: User, key: str) -> None:
    await seed(session, user, ui_state={key: {C1: "2026-11-20T10:00:00.000Z"}})
    state = await ui_state_after(client, {key: {C2: "2026-11-25T09:00:00.000Z"}})
    assert state[key] == {C1: "2026-11-20T10:00:00.000Z", C2: "2026-11-25T09:00:00.000Z"}

  @pytest.mark.parametrize("key", ["first_thing_closed", "hem_questions_passed"])
  async def test_returns_400_when_a_per_company_timestamp_key_is_not_a_company_uuid(self, client: httpx.AsyncClient, key: str) -> None:
    assert (await post(client, {key: {"not-a-uuid": "2026-11-25T09:00:00.000Z"}})).status_code == 400

  @pytest.mark.parametrize("key", ["first_thing_closed", "hem_questions_passed"])
  async def test_returns_400_when_a_per_company_value_is_not_a_timestamp(self, client: httpx.AsyncClient, key: str) -> None:
    assert (await post(client, {key: {C1: "yes"}})).status_code == 400

  async def test_merges_start_page_per_company_so_choosing_for_one_company_keeps_the_others(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    await seed(session, user, ui_state={"start_page": {C1: "bookkeeping"}})
    state = await ui_state_after(client, {"start_page": {C2: "supplier_invoices"}})
    assert state["start_page"] == {C1: "bookkeeping", C2: "supplier_invoices"}

  async def test_returns_400_for_a_start_page_that_is_not_one_of_the_choices(self, client: httpx.AsyncClient) -> None:
    for page in ["payroll", "/settings", "https://evil.example/"]:
      assert (await post(client, {"start_page": {C1: page}})).status_code == 400

  async def test_returns_400_when_a_start_page_key_is_not_a_company_uuid(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"start_page": {"not-a-uuid": "bookkeeping"}})).status_code == 400

  async def test_stores_the_discord_invite_dismissal_beside_the_existing_keys(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await seed(session, user, ui_state={"tx_columns": {"hidden": ["date"]}})
    state = await ui_state_after(client, {"discord_invite_dismissed_at": "2026-11-10T12:00:00.000Z"})
    assert state == {"tx_columns": {"hidden": ["date"]}, "discord_invite_dismissed_at": "2026-11-10T12:00:00.000Z"}

  async def test_stores_the_hidden_support_button_beside_the_existing_keys_and_shows_it_again(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    await seed(session, user, ui_state={"tx_columns": {"hidden": ["date"]}})
    assert await ui_state_after(client, {"support_fab_hidden": True}) == {"tx_columns": {"hidden": ["date"]}, "support_fab_hidden": True}
    assert await ui_state_after(client, {"support_fab_hidden": False}) == {"tx_columns": {"hidden": ["date"]}, "support_fab_hidden": False}

  async def test_stores_the_verifikat_list_row_density_beside_the_existing_keys_and_switches_it_back(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    await seed(session, user, ui_state={"tx_columns": {"hidden": ["date"]}})
    assert await ui_state_after(client, {"journal_density": "compact"}) == {"tx_columns": {"hidden": ["date"]}, "journal_density": "compact"}
    assert await ui_state_after(client, {"journal_density": "comfortable"}) == {"tx_columns": {"hidden": ["date"]}, "journal_density": "comfortable"}

  async def test_returns_400_on_an_unknown_journal_density_value(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"journal_density": "tiny"})).status_code == 400

  async def test_returns_400_when_support_fab_hidden_is_not_a_boolean(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"support_fab_hidden": "yes"})).status_code == 400

  async def test_returns_400_when_discord_invite_dismissed_at_is_not_an_iso_timestamp(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"discord_invite_dismissed_at": "yes"})).status_code == 400

  async def test_stores_the_favourite_menu_rows_whole_in_the_order_sent_beside_the_existing_keys(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    await seed(session, user, ui_state={"tx_columns": {"hidden": ["date"]}, "nav_favorites": ["/invoices", "/dimensions"]})
    favourites = ["/accounts", "/reports/vat-declaration", "/wiki?view=map"]
    # Replaced, never merged: the rows left out of the new list are gone.
    assert await ui_state_after(client, {"nav_favorites": favourites}) == {"tx_columns": {"hidden": ["date"]}, "nav_favorites": favourites}

  async def test_stores_an_empty_favourites_list_when_the_last_one_is_removed(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await seed(session, user, ui_state={"nav_favorites": ["/accounts"]})
    assert await ui_state_after(client, {"nav_favorites": []}) == {"nav_favorites": []}

  async def test_leaves_the_stored_favourites_alone_when_another_key_is_written(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await seed(session, user, ui_state={"nav_favorites": ["/accounts"]})
    assert await ui_state_after(client, {"support_fab_hidden": True}) == {"nav_favorites": ["/accounts"], "support_fab_hidden": True}

  async def test_stores_as_many_favourites_as_the_cap_allows(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"nav_favorites": [f"/page-{i}" for i in range(12)]})).status_code == 200

  async def test_returns_400_when_nav_favorites_is_not_a_list(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"nav_favorites": "/accounts"})).status_code == 400
    assert (await post(client, {"nav_favorites": {"hrefs": ["/accounts"]}})).status_code == 400

  async def test_returns_400_when_nav_favorites_holds_more_than_the_cap(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"nav_favorites": [f"/page-{i}" for i in range(13)]})).status_code == 400

  async def test_returns_400_when_a_nav_favorites_entry_is_not_a_route_path(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"nav_favorites": ["/accounts", "invoices"]})).status_code == 400
    assert (await post(client, {"nav_favorites": ["https://example.com/accounts"]})).status_code == 400
    assert (await post(client, {"nav_favorites": [42]})).status_code == 400

  async def test_returns_400_when_a_nav_favorites_entry_is_longer_than_a_route_path_gets(self, client: httpx.AsyncClient) -> None:
    assert (await post(client, {"nav_favorites": ["/" + "a" * 200]})).status_code == 400


class TestOwnerValueStubs:
  """Pins the owner-module values auth.delta.02 copied before their owners land (RULINGS 1)."""

  async def test_skippable_setup_steps(self) -> None:
    # src/lib/onboarding/checklist.ts
    assert SKIPPABLE_SETUP_STEPS == ("skatteverket", "receipts", "claude")
    assert get_args(SkippableSetupStep.__value__) == SKIPPABLE_SETUP_STEPS

  async def test_nav_favorites_cap(self) -> None:
    # src/lib/navigation/favorites.ts
    assert NAV_FAVORITES_CAP == 12

  async def test_start_pages(self) -> None:
    # src/lib/company/start-page.ts
    assert [(p.id, p.path, p.label_key) for p in START_PAGES] == [
      ("todo", "/", "v2_todo"),
      ("bookkeeping", "/bookkeeping", "bookkeeping"),
      ("to_book", "/att-bokfora", "v3_to_book"),
      ("supplier_invoices", "/supplier-invoices", "supplier_invoices"),
      ("invoices", "/invoices", "invoices"),
      ("reports", "/reports/resultatrapport", "reports"),
    ]
    assert get_args(StartPageId.__value__) == START_PAGE_IDS

  async def test_stored_start_pages_drops_what_it_does_not_know(self) -> None:
    assert stored_start_pages({C1: "bookkeeping", C2: "payroll", "x": ["todo"]}) == {C1: "bookkeeping"}
    for value in (None, [], "todo", 3):
      assert stored_start_pages(value) == {}


# ── locale and profile (no Accounted tests; their contract) ──────────────────────────────────────────────────


class TestLocaleAndProfile:
  async def test_saves_the_locale_and_sets_the_cookie(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    res = await client.post("/user/locale", json={"locale": "en"})
    assert res.status_code == 200
    assert res.json() == {"data": {"locale": "en"}}
    assert "gnubok-locale=en" in res.headers["set-cookie"]
    assert "max-age=31536000" in res.headers["set-cookie"].lower()
    locale = (await session.execute(text("SELECT locale FROM user_preferences WHERE user_id = :u"), {"u": user.id})).scalar_one()
    assert locale == "en"
    assert (await client.post("/user/locale", json={"locale": "de"})).json() == {"error": "Invalid locale"}

  async def test_marks_the_locale_cookie_secure_behind_an_https_edge(self, client: httpx.AsyncClient) -> None:
    res = await client.post("/user/locale", json={"locale": "sv"}, headers={"x-forwarded-proto": "https"})
    assert "secure" in res.headers["set-cookie"].lower()

  async def test_saves_the_trimmed_full_name_and_mirrors_it_to_the_identity_provider(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, idp: InMemoryIdentityProvider
  ) -> None:
    idp.add_user("auth0|test-user", "test@example.com", user_metadata={"avatar": "x"})
    res = await client.post("/user/profile", json={"full_name": "  Anna Andersson "})
    assert res.json() == {"data": {"full_name": "Anna Andersson"}}
    name = (await session.execute(text("SELECT full_name FROM profiles WHERE id = :u"), {"u": user.id})).scalar_one()
    assert name == "Anna Andersson"
    assert idp.users["auth0|test-user"].user_metadata == {"avatar": "x", "full_name": "Anna Andersson"}
    assert (await client.post("/user/profile", json={"full_name": "   "})).json() == {"error": "Invalid name"}
