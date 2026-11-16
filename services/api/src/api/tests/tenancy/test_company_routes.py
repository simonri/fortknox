"""Ports of the company route tests (src/app/api/company/**/__tests__/route.test.ts):

- company/[id]/delete (14), company/current (14), company/check-org-number (6), company/search (9),
  company/[id]/migration-reset (10), company/[id]/migration-reset/archive (12).

Accounted mocked the Supabase client; here the routes read and write the migrated database and only other modules'
stubs (SCB, the migration-reset RPCs, the full-archive export, the mail seam, the event bus) are replaced per test,
as vi.mock replaced them.
"""

import re
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.common.route_context import request_user
from api.companies import endpoints, entity_type_change
from api.models.user import User
from api.parties.service import ScbApiError, ScbCandidate, ScbSearchResult
from api.reports.full_archive_export import ArchiveSizeEstimate
from api.settings import settings
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user, scalar
from api.tests.tenancy.conftest import Guards, fake_while_stubbed, make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override


# ── POST /company/{id}/delete ────────────────────────────────────────────────────────────────────────────────


@dataclass
class DeleteSeams:
  emitted: list[dict[str, Any]] = field(default_factory=list)
  ended: list[tuple[UUID, UUID]] = field(default_factory=list)
  end_error: Exception | None = None


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> DeleteSeams:
  s = DeleteSeams()

  async def emit(event: Any, *, session: Any) -> None:
    s.emitted.append({"type": event.type, "payload": event.payload.to_wire()})

  async def end_company_grants(company_id: UUID, user_id: UUID) -> None:
    if s.end_error is not None:
      raise s.end_error
    s.ended.append((company_id, user_id))

  monkeypatch.setattr(endpoints.events.event_bus, "emit", emit)
  monkeypatch.setattr(endpoints.mail_service, "end_company_grants", end_company_grants)
  return s


async def insert_store_connections(session: AsyncSession, company_id: UUID, user_id: UUID) -> dict[str, UUID]:
  ids: dict[str, UUID] = {}
  for table, extra in (
    ("woocommerce_connections", {"store_url": "https://shop.example"}),
    ("shopify_connections", {"shop_domain": "acme.myshopify.com"}),
    ("zettle_connections", {}),
    ("stripe_connections", {}),
  ):
    row_id = uuid4()
    columns = ", ".join(["id", "company_id", "user_id", "status", *extra])
    values = ", ".join([":id", ":c", ":u", "'pending'", *(f":{k}" for k in extra)])
    await session.execute(text(f"INSERT INTO {table} ({columns}) VALUES ({values})"), {"id": row_id, "c": company_id, "u": user_id, **extra})
    ids[table] = row_id
  return ids


async def audit_rows(session: AsyncSession, company_id: UUID, table_name: str) -> list[Any]:
  return (
    await session.execute(
      text("SELECT action, table_name, record_id, user_id, company_id, new_state FROM audit_log WHERE company_id = :c AND table_name = :t"),
      {"c": company_id, "t": table_name},
    )
  ).all()


def delete_body(name: str = "Acme AB") -> dict[str, Any]:
  return {"json": {"confirm_name": name}}


class TestDeleteCompany:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, seams: DeleteSeams) -> None:
    response = await anonymous(app, "POST", f"/company/{uuid4()}/delete", **delete_body())
    assert response.status_code == 401

  async def test_returns_400_when_confirm_name_does_not_match(self, client: httpx.AsyncClient, company: UUID, seams: DeleteSeams) -> None:
    response = await client.post(f"/company/{company}/delete", **delete_body("Wrong Name"))
    assert response.status_code == 400
    assert "error" in response.json()

  async def test_accepts_the_settings_display_name_when_companies_name_is_stale(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, seams: DeleteSeams
  ) -> None:
    company_id = await make_company(session, user, name="Gammalt namn")
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, company_name) VALUES (:c, :u, 'Nytt namn')"), {"c": company_id, "u": user.id}
    )
    response = await client.post(f"/company/{company_id}/delete", **delete_body("Nytt namn"))
    assert response.status_code == 200

  async def test_rejects_the_stale_companies_name_when_a_settings_name_exists(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, seams: DeleteSeams
  ) -> None:
    company_id = await make_company(session, user, name="Gammalt namn")
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, company_name) VALUES (:c, :u, 'Nytt namn')"), {"c": company_id, "u": user.id}
    )
    response = await client.post(f"/company/{company_id}/delete", **delete_body("Gammalt namn"))
    assert response.status_code == 400

  async def test_returns_403_when_caller_is_member_but_not_owner(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, seams: DeleteSeams
  ) -> None:
    company_id = await make_company(session, user, role="member")
    response = await client.post(f"/company/{company_id}/delete", **delete_body())
    assert response.status_code == 403
    assert response.json() == {"error": "Endast ägaren kan radera ett företag."}

  async def test_returns_404_when_company_is_already_archived(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, seams: DeleteSeams
  ) -> None:
    await session.execute(text("UPDATE companies SET archived_at = '2026-01-01T00:00:00Z' WHERE id = :c"), {"c": company})
    response = await client.post(f"/company/{company}/delete", **delete_body())
    assert response.status_code == 404

  async def test_archives_company_writes_audit_log_emits_event_on_happy_path(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, seams: DeleteSeams
  ) -> None:
    response = await client.post(f"/company/{company}/delete", **delete_body())
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["companyId"] == str(company)
    assert data["archivedAt"]

    row = (await session.execute(text("SELECT archived_at, archived_by FROM companies WHERE id = :c"), {"c": company})).one()
    assert row.archived_at is not None
    assert row.archived_by == user.id
    # The preference pointing here is cleared.
    assert await scalar(session, "SELECT active_company_id FROM user_preferences WHERE user_id = :u", u=user.id) is None

    audits = await audit_rows(session, company, "companies")
    assert any(a.action == "DELETE" and a.record_id == company and a.user_id == user.id for a in audits)

    assert len(seams.emitted) == 1
    assert seams.emitted[0]["type"] == "company.deleted"
    assert seams.emitted[0]["payload"]["companyId"] == str(company)
    assert seams.emitted[0]["payload"]["userId"] == str(user.id)

  async def test_revokes_store_connections_on_archive(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, seams: DeleteSeams
  ) -> None:
    ids = await insert_store_connections(session, company, user.id)
    response = await client.post(f"/company/{company}/delete", **delete_body())
    assert response.status_code == 200
    for table, nulled in endpoints.STORE_CONNECTION_REVOKES:
      row = (await session.execute(text(f"SELECT * FROM {table} WHERE id = :id"), {"id": ids[table]})).mappings().one()
      assert row["status"] == "revoked"
      assert row["disconnected_at"] is not None
      for column in nulled:
        assert row[column] is None

  async def test_writes_audit_log_rows_for_each_revoked_connection(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, seams: DeleteSeams
  ) -> None:
    ids = await insert_store_connections(session, company, user.id)
    response = await client.post(f"/company/{company}/delete", **delete_body())
    assert response.status_code == 200
    for table, row_id in ids.items():
      rows = await audit_rows(session, company, table)
      assert [(r.action, r.record_id, r.user_id, r.new_state["status"]) for r in rows] == [("UPDATE", row_id, user.id, "revoked")]

  async def test_still_archives_the_company_when_a_connection_revoke_update_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, seams: DeleteSeams, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    ids = await insert_store_connections(session, company, user.id)
    real = endpoints.revoke_store_connections

    async def failing(session: AsyncSession, table: str, *args: Any) -> list[str]:
      if table == "woocommerce_connections":
        raise RuntimeError("boom")
      return await real(session, table, *args)

    monkeypatch.setattr(endpoints, "revoke_store_connections", failing)
    response = await client.post(f"/company/{company}/delete", **delete_body())
    assert response.status_code == 200
    assert await scalar(session, "SELECT archived_at IS NOT NULL FROM companies WHERE id = :c", c=company)
    assert await audit_rows(session, company, "woocommerce_connections") == []
    assert len(await audit_rows(session, company, "shopify_connections")) == 1
    assert len(await audit_rows(session, company, "zettle_connections")) == 1
    assert ids

  async def test_ends_the_companys_mailbox_grants_as_the_archiving_owner(
    self, client: httpx.AsyncClient, user: User, company: UUID, seams: DeleteSeams
  ) -> None:
    response = await client.post(f"/company/{company}/delete", **delete_body())
    assert response.status_code == 200
    assert seams.ended == [(company, user.id)]

  async def test_still_archives_when_the_grants_cannot_be_ended(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, seams: DeleteSeams
  ) -> None:
    seams.end_error = RuntimeError("google down")
    response = await client.post(f"/company/{company}/delete", **delete_body())
    assert response.status_code == 200
    assert await scalar(session, "SELECT archived_at IS NOT NULL FROM companies WHERE id = :c", c=company)

  async def test_falls_back_to_companies_name_when_the_settings_name_lookup_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, seams: DeleteSeams
  ) -> None:
    # Not in Accounted's suite. route.ts ignored the company_settings error and compared against companies.name.
    await session.execute(text("ALTER TABLE company_settings RENAME COLUMN company_name TO company_name_gone"))
    response = await client.post(f"/company/{company}/delete", **delete_body())
    assert response.status_code == 200
    assert await scalar(session, "SELECT archived_at IS NOT NULL FROM companies WHERE id = :c", c=company)

  async def test_still_archives_when_clearing_the_active_company_preference_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, seams: DeleteSeams
  ) -> None:
    # Not in Accounted's suite. route.ts ignored the user_preferences update error; the archive stands.
    await session.execute(text("CREATE FUNCTION pg_temp.refuse_pref() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'boom'; END $$"))
    await session.execute(text("CREATE TRIGGER refuse_pref BEFORE UPDATE ON user_preferences FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_pref()"))
    response = await client.post(f"/company/{company}/delete", **delete_body())
    assert response.status_code == 200
    assert await scalar(session, "SELECT archived_at IS NOT NULL FROM companies WHERE id = :c", c=company)
    assert await scalar(session, "SELECT active_company_id FROM user_preferences WHERE user_id = :u", u=user.id) == company
    assert len(seams.emitted) == 1

  async def test_ends_nothing_when_the_archive_itself_failed(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, seams: DeleteSeams) -> None:
    # The archive write fails in the database (Accounted's mock returned an error for the companies update).
    await session.execute(
      text("""
        CREATE FUNCTION pg_temp.refuse_archive() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'boom'; END $$
      """)
    )
    await session.execute(text("CREATE TRIGGER refuse_archive BEFORE UPDATE ON companies FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_archive()"))
    response = await client.post(f"/company/{company}/delete", **delete_body())
    assert response.status_code == 500
    assert response.json() == {"error": "Kunde inte radera företaget."}
    assert seams.ended == []

  async def test_ends_nothing_for_someone_who_may_not_archive_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, seams: DeleteSeams
  ) -> None:
    company_id = await make_company(session, user, role="member")
    response = await client.post(f"/company/{company_id}/delete", **delete_body())
    assert response.status_code == 403
    assert seams.ended == []


# ── /company/current ─────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class FakeCorrection:
  calls: list[dict[str, Any]] = field(default_factory=list)
  result: dict[str, Any] | None = None


@pytest.fixture
def correction(monkeypatch: pytest.MonkeyPatch) -> FakeCorrection:
  """The correct_company_entity_type service, replaced as Accounted's tests queued the RPC answer; an ok answer
  applies the change, as the RPC does."""
  fake = FakeCorrection()

  async def correct(session: AsyncSession, user_id: UUID, company_id: UUID, entity_type: str, accounting_framework: str | None = None) -> dict[str, Any]:
    fake.calls.append({"company_id": company_id, "entity_type": entity_type, "accounting_framework": accounting_framework})
    result = fake.result or {"ok": True, "changed": True, "entity_type": entity_type}
    if result.get("ok"):
      await session.execute(
        text("UPDATE companies SET entity_type = :e, accounting_framework = COALESCE(:f, accounting_framework) WHERE id = :c"),
        {"e": entity_type, "f": accounting_framework, "c": company_id},
      )
    return result

  monkeypatch.setattr(entity_type_change, "correct_company_entity_type", correct)
  return fake


@pytest.fixture
def ekonomisk_forening_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
  # The correction may only land on a creatable form; the beta flag is on for these tests and switched off in the
  # one that proves the gate.
  monkeypatch.setattr(settings, "EKONOMISK_FORENING_ENABLED", "true")


async def set_form(session: AsyncSession, company_id: UUID, entity_type: str, framework: str) -> None:
  await session.execute(
    text("UPDATE companies SET entity_type = :e, accounting_framework = :f WHERE id = :c"), {"e": entity_type, "f": framework, "c": company_id}
  )


@pytest.mark.usefixtures("ekonomisk_forening_enabled")
class TestCurrentCompany:
  async def test_get_returns_401_with_no_store_when_unauthenticated(self, app: FastAPI) -> None:
    response = await anonymous(app, "GET", "/company/current")
    assert response.status_code == 401
    assert response.headers["Cache-Control"] == "private, no-store"

  async def test_get_returns_null_company_id_when_the_user_has_no_active_company(self, client: httpx.AsyncClient, user: User) -> None:
    response = await client.get("/company/current")
    assert response.status_code == 200
    assert response.json() == {"companyId": None}
    assert response.headers["Cache-Control"] == "private, no-store"

  async def test_returns_403_for_anyone_who_is_not_owner_or_admin_before_touching_the_table(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, write_guards: Guards
  ) -> None:
    company_id = await make_company(session, user, role="member")
    response = await client.patch("/company/current", json={"accounting_framework": "k2"})
    assert response.status_code == 403
    assert write_guards.admin_calls == [company_id]
    assert await scalar(session, "SELECT accounting_framework FROM companies WHERE id = :c", c=company_id) == "k2"

  async def test_rejects_k3_for_enskild_firma_with_400(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await set_form(session, company, "enskild_firma", "k2")
    response = await client.patch("/company/current", json={"accounting_framework": "k3"})
    assert response.status_code == 400
    assert "aktiebolag" in response.json()["error"]

  async def test_rejects_k3_for_an_ideell_forening_with_400(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await set_form(session, company, "ideell_forening", "k2")
    response = await client.patch("/company/current", json={"accounting_framework": "k3"})
    assert response.status_code == 400

  async def test_keeps_an_ekonomisk_forening_on_k2(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await set_form(session, company, "ekonomisk_forening", "k2")
    response = await client.patch("/company/current", json={"accounting_framework": "k3"})
    assert response.status_code == 400
    assert "ekonomisk förening" in response.json()["error"]

  async def test_refuses_a_legal_form_change_that_would_leave_k3_on_a_form_that_cannot_carry_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, correction: FakeCorrection
  ) -> None:
    await set_form(session, company, "aktiebolag", "k3")
    response = await client.patch("/company/current", json={"entity_type": "ekonomisk_forening"})
    assert response.status_code == 400
    assert "K2" in response.json()["error"]
    assert correction.calls == []

  async def test_accepts_the_same_change_when_the_request_also_moves_the_company_to_k2(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, correction: FakeCorrection
  ) -> None:
    await set_form(session, company, "aktiebolag", "k3")
    response = await client.patch("/company/current", json={"entity_type": "ekonomisk_forening", "accounting_framework": "k2"})
    assert response.status_code == 200
    assert response.json()["data"] == {"id": str(company), "entity_type": "ekonomisk_forening", "accounting_framework": "k2"}
    # The framework rides in the same transaction as the legal form.
    assert correction.calls == [{"company_id": company, "entity_type": "ekonomisk_forening", "accounting_framework": "k2"}]

  async def test_judges_k3_against_the_form_the_company_is_moving_to(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, correction: FakeCorrection
  ) -> None:
    await set_form(session, company, "ekonomisk_forening", "k2")
    response = await client.patch("/company/current", json={"entity_type": "aktiebolag", "accounting_framework": "k3"})
    assert response.status_code == 200
    assert response.json()["data"] == {"id": str(company), "entity_type": "aktiebolag", "accounting_framework": "k3"}

  async def test_corrects_the_legal_form_through_the_owner_only_service_when_the_books_are_empty(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, correction: FakeCorrection
  ) -> None:
    await set_form(session, company, "aktiebolag", "k2")
    response = await client.patch("/company/current", json={"entity_type": "ekonomisk_forening"})
    assert response.status_code == 200
    assert response.json()["data"]["entity_type"] == "ekonomisk_forening"
    assert correction.calls == [{"company_id": company, "entity_type": "ekonomisk_forening", "accounting_framework": None}]

  async def test_maps_a_refused_legal_form_change_to_a_conflict_with_the_swedish_reason(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, correction: FakeCorrection
  ) -> None:
    correction.result = {"ok": False, "code": "ENTITY_TYPE_CHANGE_BOOKS_NOT_EMPTY", "journal_entries": 3}
    response = await client.patch("/company/current", json={"entity_type": "ekonomisk_forening"})
    assert response.status_code == 409
    assert response.json()["code"] == "ENTITY_TYPE_CHANGE_BOOKS_NOT_EMPTY"
    assert "verifikat" in response.json()["error"]

  async def test_refuses_a_correction_to_a_beta_form_whose_creation_flag_is_off(
    self, client: httpx.AsyncClient, company: UUID, correction: FakeCorrection, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "EKONOMISK_FORENING_ENABLED", "")
    response = await client.patch("/company/current", json={"entity_type": "ekonomisk_forening"})
    assert response.status_code == 400
    assert response.json()["code"] == "ENTITY_TYPE_CHANGE_UNSUPPORTED"
    assert correction.calls == []

  async def test_rejects_an_unknown_legal_form_with_400_before_touching_the_database(
    self, client: httpx.AsyncClient, company: UUID, correction: FakeCorrection
  ) -> None:
    response = await client.patch("/company/current", json={"entity_type": "handelsbolag"})
    assert response.status_code == 400
    assert correction.calls == []

  async def test_updates_the_framework_for_an_aktiebolag(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    response = await client.patch("/company/current", json={"accounting_framework": "k3"})
    assert response.status_code == 200
    assert response.json()["data"]["accounting_framework"] == "k3"
    assert await scalar(session, "SELECT accounting_framework FROM companies WHERE id = :c", c=company) == "k3"


# ── GET /company/check-org-number ────────────────────────────────────────────────────────────────────────────


def luhn(number: str) -> bool:
  """The Luhn mod-10 check bankgiro/luhn.ts implements (purchasing's stub, api.payment_files.service.luhn_validate)."""
  total = 0
  for i, ch in enumerate(reversed(number)):
    d = int(ch)
    if i % 2 == 1:
      d = d * 2 - 9 if d * 2 > 9 else d * 2
    total += d
  return total % 10 == 0


@pytest.fixture(autouse=False)
def luhn_check(monkeypatch: pytest.MonkeyPatch) -> None:
  from api.payment_files import service as payment_files

  fake_while_stubbed(monkeypatch, payment_files, "luhn_validate", luhn, "0")


# ── GET /company ─────────────────────────────────────────────────────────────────────────────────────────────


class TestListCompanies:
  """Not in Accounted's suite. route.ts answered { data: companies } and the danger zone reads `.data`."""

  async def make_four(self, session: AsyncSession, user: User) -> dict[str, UUID]:
    companies = {
      "owned": await make_company(session, user, name="Ägt AB", active=False),
      "member": await make_company(session, user, name="Medlem AB", role="member", active=False),
      "owned_archived": await make_company(session, user, name="Ägt arkiverat AB", active=False),
      "member_archived": await make_company(session, user, name="Medlem arkiverat AB", role="member", active=False),
    }
    for key in ("owned_archived", "member_archived"):
      await session.execute(text("UPDATE companies SET archived_at = '2026-08-18T09:00:00Z' WHERE id = :c"), {"c": companies[key]})
    # Someone else's company never appears.
    other = await insert_user(session)
    await make_company(session, other, name="Någon annans AB", active=False)
    return companies

  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/company")).status_code == 401

  @pytest.mark.parametrize(
    ("params", "expected"),
    [
      ({}, {"owned", "member"}),
      ({"owned": "true"}, {"owned"}),
      # companies_select (id IN user_company_ids()) hid archived companies from Accounted's !inner join, so
      # ?archived=true never returned them.
      ({"archived": "true"}, {"owned", "member"}),
      ({"owned": "true", "archived": "true"}, {"owned"}),
    ],
  )
  async def test_lists_the_callers_companies_under_data_with_the_owned_and_archived_filters(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, params: dict[str, str], expected: set[str]
  ) -> None:
    companies = await self.make_four(session, user)
    response = await client.get("/company", params=params)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"data"}
    assert {row["id"] for row in body["data"]} == {str(companies[key]) for key in expected}
    by_id = {row["id"]: row for row in body["data"]}
    owned = by_id[str(companies["owned"])]
    assert owned == {"id": str(companies["owned"]), "name": "Ägt AB", "archived_at": None, "role": "owner"}
    if "member" in expected:
      assert by_id[str(companies["member"])]["role"] == "member"


@pytest.mark.usefixtures("luhn_check")
class TestCheckOrgNumber:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    response = await anonymous(app, "GET", "/company/check-org-number", params={"org_number": "5560125790"})
    assert response.status_code == 401

  async def test_returns_400_when_org_number_is_missing(self, client: httpx.AsyncClient) -> None:
    response = await client.get("/company/check-org-number")
    assert response.status_code == 400
    assert response.json() == {"error": "org_number is required"}

  async def test_returns_exists_false_for_malformed_org_number(self, client: httpx.AsyncClient) -> None:
    response = await client.get("/company/check-org-number", params={"org_number": "not-a-number"})
    assert response.status_code == 200
    assert response.json() == {"data": {"exists": False, "companies": []}}

  async def test_reports_the_users_own_matching_companies(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("UPDATE companies SET org_number = '5560125790' WHERE id = :c"), {"c": company})
    # Another account's company with the same org number never leaves the server.
    other = await insert_user(session)
    other_company = await insert_company(session, other, name="Någon annans AB")
    await insert_company_member(session, other_company, other)
    await session.execute(text("UPDATE companies SET org_number = '5560125790' WHERE id = :c"), {"c": other_company})
    # Hyphenated input still matches the stored 10-digit canonical.
    response = await client.get("/company/check-org-number", params={"org_number": "556012-5790"})
    assert response.status_code == 200
    assert response.json() == {"data": {"exists": True, "companies": [{"id": str(company), "name": "Acme AB"}]}}

  async def test_returns_exists_false_when_the_user_has_no_company_with_that_org_number(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.get("/company/check-org-number", params={"org_number": "5560125790"})
    assert response.status_code == 200
    assert response.json()["data"]["exists"] is False

  async def test_returns_500_when_the_query_errors(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    real_text = endpoints.text

    def broken(sql: str) -> Any:
      return real_text(sql.replace("c.org_number = :o", "c.org_number = :o AND 1/0 = 1") if "org_number = :o" in sql else sql)

    monkeypatch.setattr(endpoints, "text", broken)
    response = await client.get("/company/check-org-number", params={"org_number": "5560125790"})
    assert response.status_code == 500
    assert "error" in response.json()


# ── GET /company/search ──────────────────────────────────────────────────────────────────────────────────────


def candidate(**over: Any) -> ScbCandidate:
  values: dict[str, Any] = {"org_number": "5566778899", "name": "Testbrand AB", "city": "Malmö", "legal_form_code": "49", "active": True, **over}
  return ScbCandidate(**values)


@dataclass
class FakeScb:
  configured: bool = True
  calls: list[tuple[str, bool]] = field(default_factory=list)
  result: ScbSearchResult | Exception = field(default_factory=lambda: ScbSearchResult([], False))


@pytest.fixture
def scb(monkeypatch: pytest.MonkeyPatch) -> FakeScb:
  fake = FakeScb()

  async def search(query: str, *, include_sole_traders: bool) -> ScbSearchResult:
    fake.calls.append((query, include_sole_traders))
    if isinstance(fake.result, Exception):
      raise fake.result
    return fake.result

  monkeypatch.setattr(endpoints.parties, "is_scb_configured", lambda: fake.configured)
  monkeypatch.setattr(endpoints.parties, "scb_search_by_name", search)
  # toCompanySuggestion is company_lookup's (stub); the rows it maps are compared in the needs_stub case.
  monkeypatch.setattr(endpoints.company_lookup, "to_company_suggestion", lambda c: {"orgNumber": c.org_number, "name": c.name})
  return fake


class TestCompanySearch:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, scb: FakeScb) -> None:
    response = await anonymous(app, "GET", "/company/search", params={"q": "Testbrand"})
    assert response.status_code == 401
    assert scb.calls == []

  async def test_returns_400_for_a_query_shorter_than_three_characters(self, client: httpx.AsyncClient, scb: FakeScb) -> None:
    assert (await client.get("/company/search", params={"q": "Te"})).status_code == 400
    assert scb.calls == []

  async def test_returns_400_when_q_is_missing(self, client: httpx.AsyncClient, scb: FakeScb) -> None:
    assert (await client.get("/company/search")).status_code == 400

  async def test_returns_400_for_a_number(self, client: httpx.AsyncClient, scb: FakeScb) -> None:
    response = await client.get("/company/search", params={"q": "556677-8899"})
    assert response.status_code == 400
    assert scb.calls == []

  async def test_returns_503_scb_not_configured_without_credentials(self, client: httpx.AsyncClient, scb: FakeScb) -> None:
    scb.configured = False
    response = await client.get("/company/search", params={"q": "Testbrand"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SCB_NOT_CONFIGURED"
    assert scb.calls == []

  @pytest.mark.needs_stub("api.company_lookup.service.to_company_suggestion")
  async def test_asks_scb_with_sole_traders_included_and_maps_the_rows_the_picker_needs(
    self, client: httpx.AsyncClient, scb: FakeScb, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.company_lookup import service as company_lookup

    monkeypatch.setattr(endpoints.company_lookup, "to_company_suggestion", company_lookup.to_company_suggestion)
    scb.result = ScbSearchResult([candidate(), candidate(org_number="8001011234", name="ANDERSSON, ANNA", legal_form_code="10", city="Lund")], truncated=False)
    response = await client.get("/company/search", params={"q": "Testbrand"})
    assert response.status_code == 200
    assert scb.calls == [("Testbrand", True)]
    assert response.json()["data"] == {
      "suggestions": [
        {"orgNumber": "5566778899", "name": "Testbrand AB", "city": "Malmö", "legalEntityType": "AB", "active": True},
        {"orgNumber": "8001011234", "name": "ANDERSSON, ANNA", "city": "Lund", "legalEntityType": "EF", "active": True},
      ],
      "truncated": False,
    }

  async def test_caps_the_list_at_the_picker_size_and_says_so(self, client: httpx.AsyncClient, scb: FakeScb) -> None:
    scb.result = ScbSearchResult([candidate(org_number=f"556677889{i}", name=f"Testbrand {i} AB") for i in range(8)], truncated=False)
    response = await client.get("/company/search", params={"q": "Test"})
    data = response.json()["data"]
    assert len(data["suggestions"]) == 6
    assert data["truncated"] is True

  async def test_passes_through_a_flood_as_an_empty_truncated_list(self, client: httpx.AsyncClient, scb: FakeScb) -> None:
    scb.result = ScbSearchResult([], truncated=True)
    response = await client.get("/company/search", params={"q": "Sve"})
    assert response.json()["data"] == {"suggestions": [], "truncated": True}

  async def test_returns_502_scb_lookup_failed_when_scb_does_not_answer(self, client: httpx.AsyncClient, scb: FakeScb) -> None:
    scb.result = ScbApiError("boom", 500)
    response = await client.get("/company/search", params={"q": "Testbrand"})
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "SCB_LOOKUP_FAILED"


# ── /company/{id}/migration-reset ────────────────────────────────────────────────────────────────────────────

VALID_RESET = {
  "confirm_name": "Testbolaget AB",
  "reason": "Den första migreringen fick fel periodindelning.",
  "confirm_no_filed_declarations": True,
  "confirm_retained_archive": True,
}


@dataclass
class FakeReset:
  calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
  result: dict[str, Any] | Exception | None = None


@pytest.fixture
def reset_rpc(monkeypatch: pytest.MonkeyPatch) -> FakeReset:
  fake = FakeReset()

  def answer() -> dict[str, Any]:
    if isinstance(fake.result, Exception):
      raise fake.result
    return fake.result or {"ok": False}

  async def eligibility(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
    fake.calls.append(("get_company_migration_reset_eligibility", {"company_id": company_id}))
    return answer()

  async def execute(session: AsyncSession, company_id: UUID, **kwargs: Any) -> dict[str, Any]:
    fake.calls.append(("reset_company_for_migration", {"company_id": company_id, **kwargs}))
    return answer()

  monkeypatch.setattr(endpoints.migration_service, "get_company_migration_reset_eligibility", eligibility)
  monkeypatch.setattr(endpoints.migration_service, "reset_company_for_migration", execute)
  return fake


class TestMigrationReset:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, reset_rpc: FakeReset) -> None:
    response = await anonymous(app, "POST", f"/company/{uuid4()}/migration-reset", json=VALID_RESET)
    assert response.status_code == 401
    assert reset_rpc.calls == []

  async def test_returns_400_when_a_strong_confirmation_is_missing(self, client: httpx.AsyncClient, company: UUID, reset_rpc: FakeReset) -> None:
    response = await client.post(f"/company/{company}/migration-reset", json={**VALID_RESET, "confirm_retained_archive": False})
    assert response.status_code == 400
    assert reset_rpc.calls == []

  async def test_returns_400_when_the_audit_reason_is_too_short(self, client: httpx.AsyncClient, company: UUID, reset_rpc: FakeReset) -> None:
    response = await client.post(f"/company/{company}/migration-reset", json={**VALID_RESET, "reason": "För kort"})
    assert response.status_code == 400
    assert reset_rpc.calls == []

  async def test_returns_404_when_the_url_is_not_the_active_company(self, client: httpx.AsyncClient, company: UUID, reset_rpc: FakeReset) -> None:
    response = await client.post(f"/company/{uuid4()}/migration-reset", json=VALID_RESET)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "COMPANY_RESET_NOT_FOUND"
    assert response.headers["Cache-Control"] == "private, no-store"
    assert reset_rpc.calls == []

  async def test_returns_403_when_the_eligibility_rpc_rejects_a_non_owner(self, client: httpx.AsyncClient, company: UUID, reset_rpc: FakeReset) -> None:
    reset_rpc.result = {"ok": False, "code": "COMPANY_RESET_FORBIDDEN"}
    response = await client.get(f"/company/{company}/migration-reset")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "COMPANY_RESET_FORBIDDEN"
    assert response.headers["Cache-Control"] == "private, no-store"

  async def test_returns_the_owner_eligibility_preview(self, client: httpx.AsyncClient, company: UUID, reset_rpc: FakeReset) -> None:
    reset_rpc.result = {
      "ok": True,
      "eligibility": {
        "eligible": True,
        "display_name": "Testbolaget AB",
        "counts": {"journal_entries": 0, "documents": 2, "voucher_sequences": 0},
        "blockers": [],
      },
    }
    response = await client.get(f"/company/{company}/migration-reset")
    assert response.status_code == 200
    assert response.json()["data"]["eligible"] is True
    assert response.json()["data"]["counts"]["documents"] == 2
    assert response.headers["Cache-Control"] == "private, no-store"
    assert reset_rpc.calls == [("get_company_migration_reset_eligibility", {"company_id": company})]

  async def test_returns_409_with_current_blockers_when_execution_is_ineligible(self, client: httpx.AsyncClient, company: UUID, reset_rpc: FakeReset) -> None:
    reset_rpc.result = {
      "ok": False,
      "code": "COMPANY_RESET_INELIGIBLE",
      "details": {"eligible": False, "blockers": [{"code": "authority_submission_detected", "count": 1}]},
    }
    response = await client.post(f"/company/{company}/migration-reset", json=VALID_RESET)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "COMPANY_RESET_INELIGIBLE"
    assert response.json()["error"]["details"]["blockers"][0]["code"] == "authority_submission_detected"

  async def test_returns_the_replacement_and_switches_the_active_company_cookie(self, client: httpx.AsyncClient, company: UUID, reset_rpc: FakeReset) -> None:
    reset_rpc.result = {
      "ok": True,
      "reset_id": "reset-1",
      "source_company_id": str(company),
      "replacement_company_id": "company-new",
      "archived_at": "2026-08-18T09:00:00.000Z",
      "counts": {"journal_entries": 0, "documents": 2},
    }
    response = await client.post(f"/company/{company}/migration-reset", json=VALID_RESET)
    assert response.status_code == 200
    assert response.json()["data"] == {
      "resetId": "reset-1",
      "sourceCompanyId": str(company),
      "replacementCompanyId": "company-new",
      "archivedAt": "2026-08-18T09:00:00.000Z",
      "retainedCounts": {"journal_entries": 0, "documents": 2},
    }
    assert "gnubok-company-id=company-new" in response.headers["set-cookie"]
    assert reset_rpc.calls == [
      (
        "reset_company_for_migration",
        {
          "company_id": company,
          "confirmed_name": VALID_RESET["confirm_name"],
          "reason": VALID_RESET["reason"],
          "confirm_no_filed_declarations": True,
          "confirm_retained_archive": True,
        },
      )
    ]

  async def test_returns_500_when_the_atomic_rpc_fails(self, client: httpx.AsyncClient, company: UUID, reset_rpc: FakeReset) -> None:
    reset_rpc.result = RuntimeError("transaction failed")
    response = await client.post(f"/company/{company}/migration-reset", json=VALID_RESET)
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "COMPANY_RESET_FAILED"

  async def test_falls_back_to_company_reset_failed_for_an_unexpected_rpc_code(self, client: httpx.AsyncClient, company: UUID, reset_rpc: FakeReset) -> None:
    reset_rpc.result = {"ok": False, "code": "SOME_INTERNAL_CODE"}
    response = await client.post(f"/company/{company}/migration-reset", json=VALID_RESET)
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "COMPANY_RESET_FAILED"
    assert response.headers["Cache-Control"] == "private, no-store"


# ── GET /company/{id}/migration-reset/archive ────────────────────────────────────────────────────────────────


@dataclass
class FakeArchive:
  estimate: ArchiveSizeEstimate = field(default_factory=lambda: ArchiveSizeEstimate(total_bytes=10_000_000, document_bytes=1_000_000, document_count=2))
  estimate_calls: list[tuple[UUID, str]] = field(default_factory=list)
  generate_calls: list[tuple[UUID, dict[str, Any]]] = field(default_factory=list)
  generate_error: Exception | None = None


@pytest.fixture
def archive(monkeypatch: pytest.MonkeyPatch) -> FakeArchive:
  fake = FakeArchive()

  async def estimate(session: AsyncSession, company_id: UUID, scope: str, period_id: UUID | None = None) -> ArchiveSizeEstimate:
    fake.estimate_calls.append((company_id, scope))
    return fake.estimate

  async def generate(session: AsyncSession, company_id: UUID, **kwargs: Any) -> bytes:
    fake.generate_calls.append((company_id, kwargs))
    if fake.generate_error is not None:
      raise fake.generate_error
    return b"\0" * 1024

  monkeypatch.setattr(endpoints.full_archive_export, "estimate_archive_size", estimate)
  monkeypatch.setattr(endpoints.full_archive_export, "generate_full_archive", generate)
  return fake


async def retained_source(session: AsyncSession, user: User, replacement: UUID, *, archived: bool = True) -> UUID:
  """An archived source company linked to the replacement by an (immutable) reset row."""
  source = await make_company(session, user, name="Testbolaget AB (arkiv)", active=False)
  if archived:
    await session.execute(text("UPDATE companies SET archived_at = '2026-08-18T14:00:00Z' WHERE id = :c"), {"c": source})
  await session.execute(
    text("""
      INSERT INTO company_migration_resets (source_company_id, replacement_company_id, actor_id, reason, confirmation_snapshot, source_counts, created_at)
      VALUES (:s, :r, :u, 'Den första migreringen fick fel periodindelning.', '{}', '{}', '2026-08-18T14:00:00Z')
    """),
    {"s": source, "r": replacement, "u": user.id},
  )
  return source


class TestMigrationResetArchive:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, archive: FakeArchive) -> None:
    response = await anonymous(app, "GET", f"/company/{uuid4()}/migration-reset/archive")
    assert response.status_code == 401
    assert archive.estimate_calls == []

  async def test_returns_404_when_the_url_is_not_the_active_replacement_company(self, client: httpx.AsyncClient, company: UUID, archive: FakeArchive) -> None:
    response = await client.get(f"/company/{uuid4()}/migration-reset/archive")
    assert response.status_code == 404
    assert response.headers["Cache-Control"] == "private, no-store"
    assert archive.estimate_calls == []

  async def test_returns_403_to_a_non_owner_replacement_member(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, archive: FakeArchive
  ) -> None:
    company_id = await make_company(session, user, role="admin")
    response = await client.get(f"/company/{company_id}/migration-reset/archive")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "COMPANY_RESET_FORBIDDEN"
    assert archive.estimate_calls == []

  async def test_returns_404_when_the_active_company_has_no_retained_reset_source(self, client: httpx.AsyncClient, company: UUID, archive: FakeArchive) -> None:
    response = await client.get(f"/company/{company}/migration-reset/archive")
    assert response.status_code == 404
    assert archive.estimate_calls == []

  async def test_returns_retained_source_metadata_and_size_for_an_owner(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, archive: FakeArchive
  ) -> None:
    source = await retained_source(session, user, company)
    response = await client.get(f"/company/{company}/migration-reset/archive", params={"estimate": "1"})
    assert response.status_code == 200
    assert response.json()["data"] == {
      "total_bytes": 10_000_000,
      "document_bytes": 1_000_000,
      "document_count": 2,
      # The stored created_at, as PostgREST carried it.
      "archived_at": "2026-08-18T14:00:00+00:00",
      "size_limit_bytes": 80 * 1024 * 1024,
      "within_limit": True,
    }
    assert response.headers["Cache-Control"] == "private, no-store"
    assert archive.estimate_calls == [(source, "all")]
    assert archive.generate_calls == []

  async def test_downloads_the_retained_source_without_changing_the_active_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, archive: FakeArchive
  ) -> None:
    source = await retained_source(session, user, company)
    response = await client.get(f"/company/{company}/migration-reset/archive")
    assert response.status_code == 200
    assert response.headers["Content-Type"] == "application/zip"
    assert re.fullmatch(r'attachment; filename="migration_reset_archive_\d{8}\.zip"', response.headers["Content-Disposition"])
    assert response.headers["Cache-Control"] == "private, no-store"
    assert archive.generate_calls == [(source, {"scope": "all", "include_documents": True})]
    assert await scalar(session, "SELECT active_company_id FROM user_preferences WHERE user_id = :u", u=user.id) == company

  async def test_requires_an_explicit_document_free_download_when_the_zip_is_over_limit(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, archive: FakeArchive
  ) -> None:
    await retained_source(session, user, company)
    archive.estimate = ArchiveSizeEstimate(total_bytes=100 * 1024 * 1024, document_bytes=92 * 1024 * 1024, document_count=10)
    response = await client.get(f"/company/{company}/migration-reset/archive")
    assert response.status_code == 413
    assert response.headers["Cache-Control"] == "private, no-store"
    assert archive.generate_calls == []

  async def test_downloads_without_documents_when_the_planned_payload_is_within_the_limit(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, archive: FakeArchive
  ) -> None:
    source = await retained_source(session, user, company)
    archive.estimate = ArchiveSizeEstimate(total_bytes=100 * 1024 * 1024, document_bytes=92 * 1024 * 1024, document_count=10)
    response = await client.get(f"/company/{company}/migration-reset/archive", params={"include_documents": "false"})
    assert response.status_code == 200
    assert archive.generate_calls == [(source, {"scope": "all", "include_documents": False})]

  async def test_blocks_a_document_free_download_when_its_planned_payload_is_still_over_the_limit(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, archive: FakeArchive
  ) -> None:
    await retained_source(session, user, company)
    archive.estimate = ArchiveSizeEstimate(total_bytes=100 * 1024 * 1024, document_bytes=10 * 1024 * 1024, document_count=10)
    response = await client.get(f"/company/{company}/migration-reset/archive", params={"include_documents": "false"})
    assert response.status_code == 413
    assert response.json() == {"error": "archive_too_large", "size_bytes": 90 * 1024 * 1024, "size_limit_bytes": 80 * 1024 * 1024}
    assert archive.generate_calls == []

  async def test_keeps_the_archive_reachable_when_retained_source_membership_changes(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, archive: FakeArchive
  ) -> None:
    source = await retained_source(session, user, company)
    # The caller is no longer a member of the retained source: access rests on owning the replacement.
    await session.execute(text("DELETE FROM company_members WHERE company_id = :s"), {"s": source})
    response = await client.get(f"/company/{company}/migration-reset/archive", params={"estimate": "1"})
    assert response.status_code == 200
    assert archive.estimate_calls == [(source, "all")]

  async def test_fails_closed_when_the_retained_source_is_not_archived(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, archive: FakeArchive
  ) -> None:
    await retained_source(session, user, company, archived=False)
    response = await client.get(f"/company/{company}/migration-reset/archive")
    assert response.status_code == 403
    assert archive.estimate_calls == []

  async def test_returns_500_when_archive_generation_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, archive: FakeArchive
  ) -> None:
    await retained_source(session, user, company)
    archive.generate_error = RuntimeError("storage unavailable")
    response = await client.get(f"/company/{company}/migration-reset/archive")
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "COMPANY_RESET_FAILED"
    assert response.headers["Cache-Control"] == "private, no-store"
