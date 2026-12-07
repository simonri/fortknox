"""Ports of src/lib/company/__tests__/start-page.test.ts (11 cases) and start-page-server.test.ts (8 cases), with
start-page.ts and start-page-server.ts ported early by tenancy.delta.07.

The queued Supabase mock of the server half becomes rows in the test database: the preferences row's ui_state, the
membership the role is read from. getActiveCompanyId stays replaced as the TS mocked it (it reports role 'owner' for
COMPANY_A), so the calls it receives are asserted; a queued `{error}` becomes the database refusing the read.
"""

import json
from typing import Any
from uuid import UUID

import pytest
from api.companies import start_page_server
from api.companies.active_company import ActiveCompanyFacts
from api.companies.start_page import DEFAULT_START_PAGE, START_PAGES, StartPageContext, is_start_page_path, start_page_for, start_page_opens, stored_start_pages
from api.companies.start_page_server import resolve_start_path
from api.models.user import User
from api.settings import settings
from api.tests.fixtures.pg import insert_company, insert_company_member
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

COMPANY_A = "7c9e6679-7425-40de-944b-e07fc1f90ae7"
COMPANY_B = "0b5f3c2a-9d41-4e6b-8a7c-1d2e3f4a5b6c"

OWNER = StartPageContext(role="owner", booking_screen_enabled=True)


class TestStartPageFor:
  def test_is_att_gora_without_a_choice_as_before_the_setting_existed(self) -> None:
    assert start_page_for(None, COMPANY_A, OWNER) is DEFAULT_START_PAGE
    assert start_page_for({}, COMPANY_A, OWNER).path == "/"

  def test_follows_the_choice_for_the_company_and_only_for_that_company(self) -> None:
    choices = {COMPANY_A: "bookkeeping", COMPANY_B: "supplier_invoices"}
    assert start_page_for(choices, COMPANY_A, OWNER).path == "/bookkeeping"
    assert start_page_for(choices, COMPANY_B, OWNER).path == "/supplier-invoices"
    assert start_page_for(choices, "11111111-2222-4333-8444-555555555555", OWNER).path == "/"

  def test_is_att_gora_without_an_active_company(self) -> None:
    assert start_page_for({COMPANY_A: "reports"}, None, OWNER).path == "/"

  def test_reads_an_unknown_or_malformed_choice_as_no_choice(self) -> None:
    assert start_page_for({COMPANY_A: "payroll"}, COMPANY_A, OWNER).path == "/"
    assert start_page_for({COMPANY_A: "/settings"}, COMPANY_A, OWNER).path == "/"
    assert start_page_for({COMPANY_A: 42}, COMPANY_A, OWNER).path == "/"
    assert start_page_for([COMPANY_A], COMPANY_A, OWNER).path == "/"
    assert start_page_for("bookkeeping", COMPANY_A, OWNER).path == "/"

  def test_lands_the_invoicing_role_on_att_gora_when_it_chose_a_page_it_cannot_open(self) -> None:
    invoicer = StartPageContext(role="invoicer", booking_screen_enabled=True)
    assert start_page_for({COMPANY_A: "bookkeeping"}, COMPANY_A, invoicer).path == "/"
    assert start_page_for({COMPANY_A: "supplier_invoices"}, COMPANY_A, invoicer).path == "/"
    assert start_page_for({COMPANY_A: "reports"}, COMPANY_A, invoicer).path == "/"
    assert start_page_for({COMPANY_A: "invoices"}, COMPANY_A, invoicer).path == "/invoices"

  @pytest.mark.parametrize("role", [None, ""])
  def test_lands_on_att_gora_when_the_role_is_not_known(self, role: str | None) -> None:
    assert start_page_for({COMPANY_A: "invoices"}, COMPANY_A, StartPageContext(role=role, booking_screen_enabled=True)).path == "/"

  def test_lands_on_att_gora_for_att_bokfora_outside_the_booking_screen_rollout(self) -> None:
    choices = {COMPANY_A: "to_book"}
    assert start_page_for(choices, COMPANY_A, OWNER).path == "/att-bokfora"
    assert start_page_for(choices, COMPANY_A, StartPageContext(role="owner", booking_screen_enabled=False)).path == "/"

  @pytest.mark.parametrize("role", ["owner", "admin", "member", "viewer"])
  def test_opens_every_page_for_owner_admin_member_and_viewer(self, role: str) -> None:
    for page in START_PAGES:
      assert start_page_for({COMPANY_A: page.id}, COMPANY_A, StartPageContext(role=role, booking_screen_enabled=True)) is page


class TestStartPageOpens:
  @pytest.mark.parametrize("role", [None, "invoicer", "viewer", "owner"])
  def test_always_opens_att_gora_whatever_the_role(self, role: str | None) -> None:
    assert start_page_opens("todo", StartPageContext(role=role, booking_screen_enabled=False)) is True

  def test_offers_the_invoicing_role_only_att_gora_and_kundfakturor(self) -> None:
    invoicer = StartPageContext(role="invoicer", booking_screen_enabled=True)
    assert [p.id for p in START_PAGES if start_page_opens(p.id, invoicer)] == ["todo", "invoices"]


class TestIsStartPagePath:
  def test_names_the_start_pages_and_nothing_else(self) -> None:
    for page in START_PAGES:
      assert is_start_page_path(page.path) is True
    for value in ["/clients", "/settings", "https://evil.example/", "//evil.example", "", None, 1]:
      assert is_start_page_path(value) is False


class TestStoredStartPages:
  def test_keeps_the_known_choices_and_drops_the_rest(self) -> None:
    assert stored_start_pages({COMPANY_A: "reports", COMPANY_B: "nope", "x": 3}) == {COMPANY_A: "reports"}
    assert stored_start_pages(None) == {}
    assert stored_start_pages(["reports"]) == {}


async def prefs(session: AsyncSession, user: User, start_page: Any) -> None:
  await session.execute(
    text("""
      INSERT INTO user_preferences (user_id, ui_state) VALUES (:u, CAST(:s AS jsonb))
      ON CONFLICT (user_id) DO UPDATE SET ui_state = EXCLUDED.ui_state
    """),
    {"u": user.id, "s": json.dumps({"start_page": start_page} if start_page is not None else {})},
  )


async def membership(session: AsyncSession, user: User, role: str) -> str:
  company_id = await insert_company(session, user.id, name="B AB")
  await insert_company_member(session, company_id, user.id, role)
  return str(company_id)


@pytest.mark.asyncio
class TestResolveStartPath:
  @pytest.fixture(autouse=True)
  def active(self, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """getActiveCompanyId as the TS mocked it: COMPANY_A, reporting role 'owner'."""
    calls: list[Any] = []
    self.answer: Any = COMPANY_A

    async def get_active_company_id(session: Any, user_id: Any, facts: ActiveCompanyFacts | None = None) -> Any:
      calls.append(user_id)
      if isinstance(self.answer, Exception):
        raise self.answer
      if facts is not None and self.answer:
        facts.role = "owner"
      return UUID(self.answer) if self.answer else None

    monkeypatch.setattr(start_page_server, "get_active_company_id", get_active_company_id)
    monkeypatch.setattr(settings, "BOOKING_SCREEN_COMPANY_IDS", "")
    self.calls = calls
    return calls

  async def test_answers_root_without_a_choice_and_reads_nothing_but_the_persons_preferences(self, session: AsyncSession, user: User) -> None:
    await prefs(session, user, None)
    assert await resolve_start_path(session, user.id) == "/"
    assert self.calls == []

  async def test_answers_the_choice_for_the_active_company_with_the_role_the_resolution_reported(self, session: AsyncSession, user: User) -> None:
    # No membership row exists: the role can only have come from the resolution.
    await prefs(session, user, {COMPANY_A: "bookkeeping", COMPANY_B: "supplier_invoices"})
    assert await resolve_start_path(session, user.id) == "/bookkeeping"

  async def test_answers_root_when_the_active_company_has_no_choice_of_its_own(self, session: AsyncSession, user: User) -> None:
    await prefs(session, user, {COMPANY_B: "supplier_invoices"})
    assert await resolve_start_path(session, user.id) == "/"

  async def test_uses_the_company_it_is_given_and_reads_the_role_there(self, session: AsyncSession, user: User) -> None:
    company_b = await membership(session, user, "member")
    await prefs(session, user, {COMPANY_A: "bookkeeping", company_b: "supplier_invoices"})
    assert await resolve_start_path(session, user.id, company_b) == "/supplier-invoices"
    assert self.calls == []

  async def test_lands_the_invoicing_role_on_root_when_its_choice_is_a_page_it_cannot_open(self, session: AsyncSession, user: User) -> None:
    company_b = await membership(session, user, "invoicer")
    await prefs(session, user, {company_b: "bookkeeping"})
    assert await resolve_start_path(session, user.id, company_b) == "/"

  async def test_lands_on_att_bokfora_only_inside_the_booking_screen_rollout(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    await prefs(session, user, {COMPANY_A: "to_book"})
    assert await resolve_start_path(session, user.id) == "/"
    monkeypatch.setattr(settings, "BOOKING_SCREEN_COMPANY_IDS", COMPANY_A)
    assert await resolve_start_path(session, user.id) == "/att-bokfora"

  async def test_answers_root_on_any_failed_read(self, session: AsyncSession, user: User) -> None:
    await prefs(session, user, {COMPANY_A: "reports", COMPANY_B: "reports"})
    await session.execute(text("ALTER TABLE company_members RENAME TO company_members_unavailable"))
    assert await resolve_start_path(session, user.id, COMPANY_B) == "/"
    await session.execute(text("ALTER TABLE company_members_unavailable RENAME TO company_members"))

    self.answer = RuntimeError("resolution failed")
    assert await resolve_start_path(session, user.id) == "/"

    await session.execute(text("ALTER TABLE user_preferences RENAME TO user_preferences_unavailable"))
    assert await resolve_start_path(session, user.id) == "/"

  async def test_answers_root_for_a_person_without_a_company(self, session: AsyncSession, user: User) -> None:
    await prefs(session, user, {COMPANY_A: "reports"})
    self.answer = None
    assert await resolve_start_path(session, user.id) == "/"
