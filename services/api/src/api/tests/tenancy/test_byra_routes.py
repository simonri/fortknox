"""Ports of the byrå route tests:

- src/app/api/byra/brand/__tests__/route.test.ts (11)
- src/app/api/byra/brand/logo/__tests__/route.test.ts (11)
- src/app/api/clients/__tests__/route.test.ts (4)
- src/app/api/clients/landing/__tests__/route.test.ts (2)
- src/app/api/clients/signup-access/__tests__/route.test.ts (11)

Accounted mocked getByraMembership and the service client; here the byrå team, its members and its brand are rows in
the migrated database and the logo files land in the test's storage folder. resolveLandingDestination is replaced
as the TS replaced it. Owner stubs the routes reach (detectFileMagic, daysUntilDeadline) are faked only while they
are stubs, so the cases run the real code once the owners land.
"""

from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.common.route_context import request_user
from api.companies import branding
from api.models.user import User
from api.settings import settings
from api.teams import endpoints as team_endpoints
from api.tests.fixtures.pg import Seeded, insert_document, insert_fiscal_period, insert_posted_journal_entry, insert_transaction, insert_user
from api.tests.tenancy.conftest import fake_while_stubbed, make_company, new_team
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PNG_MAGIC = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A])


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override


async def insert_brand(
  session: AsyncSession,
  team_id: UUID,
  *,
  app_name: str = "Siffra",
  logo_url: str | None = None,
  signup_mode: str = "invite_only",
  domain: str = "app.siffra.test",
) -> UUID:
  brand_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO brands (id, team_id, domain, app_name, brand_color, support_email, logo_url, signup_mode)
      VALUES (:id, :t, :d, :n, '#123456', 'support@siffra.test', :l, :m)
    """),
    {"id": brand_id, "t": team_id, "d": domain, "n": app_name, "l": logo_url, "m": signup_mode},
  )
  return brand_id


async def byra_team(session: AsyncSession, user: User, role: str = "owner") -> UUID:
  return await new_team(session, user, kind="byra", role=role, name="Siffra")


async def brand_values(session: AsyncSession, team_id: UUID) -> Any:
  return (await session.execute(text("SELECT app_name, logo_url, signup_mode FROM brands WHERE team_id = :t"), {"t": team_id})).one()


@pytest.fixture
def cache_clears(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
  calls: list[bool] = []
  real = branding.clear_brand_cache

  def clear() -> None:
    calls.append(True)
    real()

  monkeypatch.setattr(team_endpoints.branding, "clear_brand_cache", clear)
  return calls


async def refuse_brand_updates(session: AsyncSession) -> None:
  await session.execute(text("CREATE OR REPLACE FUNCTION pg_temp.boom() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'boom'; END $$"))
  await session.execute(text("CREATE TRIGGER boom_brands BEFORE UPDATE ON brands FOR EACH ROW EXECUTE FUNCTION pg_temp.boom()"))


# ── /byra/brand ──────────────────────────────────────────────────────────────────────────────────────────────


class TestByraBrandGet:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/byra/brand")).status_code == 401

  async def test_returns_403_for_a_user_without_a_byra_team(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await new_team(session, user, kind="personal")
    response = await client.get("/byra/brand")
    assert response.status_code == 403
    assert response.json() == {"error": "Endast för byråteam."}

  async def test_returns_has_brand_false_when_the_team_has_no_brand_row(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await byra_team(session, user)
    response = await client.get("/byra/brand")
    assert response.status_code == 200
    assert response.json()["data"] == {"hasBrand": False, "domain": None, "appName": None, "logoUrl": None, "canEdit": True}

  async def test_returns_the_brand_with_can_edit_false_for_a_plain_member(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await byra_team(session, user, role="member")
    await insert_brand(session, team_id, logo_url="https://cdn.test/logo.png")
    response = await client.get("/byra/brand")
    assert response.status_code == 200
    assert response.json()["data"] == {
      "hasBrand": True,
      "domain": "app.siffra.test",
      "appName": "Siffra",
      "logoUrl": "https://cdn.test/logo.png",
      "canEdit": False,
    }

  async def test_returns_500_when_the_brand_read_fails(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await byra_team(session, user, role="admin")
    await session.execute(text("ALTER TABLE brands RENAME TO brands_gone"))
    response = await client.get("/byra/brand")
    assert response.status_code == 500
    assert response.json() == {"error": "Kunde inte hämta varumärket."}


class TestByraBrandPatch:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", "/byra/brand", json={"appName": "Brand C"})).status_code == 401

  async def test_returns_403_for_a_plain_member(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await byra_team(session, user, role="member")
    await insert_brand(session, team_id)
    response = await client.patch("/byra/brand", json={"appName": "Brand C"})
    assert response.status_code == 403
    assert response.json() == {"error": "Endast ägare och administratörer kan ändra varumärket."}

  async def test_returns_400_for_an_empty_app_name(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await byra_team(session, user)
    await insert_brand(session, team_id)
    assert (await client.patch("/byra/brand", json={"appName": "   "})).status_code == 400
    assert (await brand_values(session, team_id)).app_name == "Siffra"

  async def test_returns_404_when_the_team_has_no_brand_row(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await byra_team(session, user)
    response = await client.patch("/byra/brand", json={"appName": "Brand C"})
    assert response.status_code == 404
    assert response.json() == {"error": "Ingen varumärkesprofil är aktiverad ännu."}

  async def test_trims_updates_app_name_and_clears_the_brand_cache(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, cache_clears: list[bool]
  ) -> None:
    team_id = await byra_team(session, user, role="admin")
    await insert_brand(session, team_id)
    response = await client.patch("/byra/brand", json={"appName": "  Brand C  "})
    assert response.status_code == 200
    assert response.json() == {"data": {"app_name": "Brand C"}}
    assert (await brand_values(session, team_id)).app_name == "Brand C"
    assert cache_clears == [True]

  async def test_returns_500_when_the_update_fails(self, client: httpx.AsyncClient, session: AsyncSession, user: User, cache_clears: list[bool]) -> None:
    team_id = await byra_team(session, user)
    await insert_brand(session, team_id)
    await refuse_brand_updates(session)
    response = await client.patch("/byra/brand", json={"appName": "Brand C"})
    assert response.status_code == 500
    assert cache_clears == []


# ── /byra/brand/logo ─────────────────────────────────────────────────────────────────────────────────────────


def logo_files(team_id: UUID) -> list[str]:
  folder = Path(settings.FILES_DIR) / "logos" / "byra" / str(team_id)
  return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


def upload(content: bytes = PNG_MAGIC + bytes(120), content_type: str = "image/png") -> dict[str, Any]:
  return {"files": {"file": ("logo.png", content, content_type)}}


@pytest.fixture
def file_magic(monkeypatch: pytest.MonkeyPatch) -> None:
  """document-service.ts detectFileMagic (bookkeeping's stub) for the signatures these cases send."""

  def detect(content: bytes) -> str | None:
    return "image/png" if content[:4] == PNG_MAGIC[:4] else None

  fake_while_stubbed(monkeypatch, team_endpoints.bookkeeping, "detect_file_magic", detect, b"")


@pytest.fixture
def deadline_days(monkeypatch: pytest.MonkeyPatch) -> None:
  """status-engine.ts daysUntilDeadline (tax's stub): whole days from today to the due date, rounded up."""
  from api.deadlines import service as deadlines

  def days(due_date: str) -> int:
    return (date.fromisoformat(due_date) - date.today()).days

  fake_while_stubbed(monkeypatch, deadlines, "days_until_deadline", days, "2026-01-01")


async def old_logo(team_id: UUID) -> None:
  from api.companies import public_files

  await public_files.upload("logos", f"byra/{team_id}/logo-old.png", PNG_MAGIC, "image/png")


@pytest.mark.usefixtures("file_magic")
class TestByraLogo:
  async def test_post_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/byra/brand/logo", **upload())).status_code == 401

  async def test_post_returns_403_for_a_user_without_a_byra_team(self, client: httpx.AsyncClient) -> None:
    assert (await client.post("/byra/brand/logo", **upload())).status_code == 403

  async def test_post_returns_403_for_a_plain_member(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await byra_team(session, user, role="member")
    await insert_brand(session, team_id)
    assert (await client.post("/byra/brand/logo", **upload())).status_code == 403

  async def test_returns_404_when_the_team_has_no_brand_row(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await byra_team(session, user)
    assert (await client.post("/byra/brand/logo", **upload())).status_code == 404

  async def test_returns_400_when_no_file_is_attached(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await byra_team(session, user)
    await insert_brand(session, team_id)
    response = await client.post("/byra/brand/logo", files={"other": ("x.txt", b"x", "text/plain")})
    assert response.status_code == 400
    assert response.json() == {"error": "Ingen fil angiven"}

  async def test_returns_400_for_a_disallowed_file_type(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await byra_team(session, user)
    await insert_brand(session, team_id)
    assert (await client.post("/byra/brand/logo", **upload(bytes(128), "application/pdf"))).status_code == 400

  async def test_uploads_purges_old_files_updates_brands_logo_url_and_clears_the_cache(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, cache_clears: list[bool], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "API_BASE_URL", "https://api.fortknox.test")
    team_id = await byra_team(session, user)
    await insert_brand(session, team_id)
    await old_logo(team_id)
    response = await client.post("/byra/brand/logo", **upload())
    assert response.status_code == 200
    [name] = logo_files(team_id)
    assert name != "logo-old.png" and name.startswith("logo-") and name.endswith(".png")
    url = f"https://api.fortknox.test/storage/v1/object/public/logos/byra/{team_id}/{name}"
    assert response.json() == {"data": {"logo_url": url}}
    assert (await brand_values(session, team_id)).logo_url == url
    assert cache_clears == [True]

  async def test_returns_500_when_the_brands_update_fails(self, client: httpx.AsyncClient, session: AsyncSession, user: User, cache_clears: list[bool]) -> None:
    team_id = await byra_team(session, user)
    await insert_brand(session, team_id)
    await refuse_brand_updates(session)
    response = await client.post("/byra/brand/logo", **upload())
    assert response.status_code == 500
    assert response.json() == {"error": "Kunde inte uppdatera varumärket."}
    assert cache_clears == []

  async def test_delete_returns_403_for_a_plain_member(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await byra_team(session, user, role="member")
    await insert_brand(session, team_id)
    assert (await client.delete("/byra/brand/logo")).status_code == 403

  async def test_delete_purges_files_nulls_logo_url_and_clears_the_cache(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, cache_clears: list[bool]
  ) -> None:
    team_id = await byra_team(session, user)
    await insert_brand(session, team_id, logo_url="https://cdn.test/logos/byra/x/logo-old.png")
    await old_logo(team_id)
    response = await client.delete("/byra/brand/logo")
    assert response.status_code == 200
    assert response.json() == {"data": {"logo_url": None}}
    assert logo_files(team_id) == []
    assert (await brand_values(session, team_id)).logo_url is None
    assert cache_clears == [True]

  async def test_refuses_an_svg_even_when_declared_as_image_png(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await byra_team(session, user)
    await insert_brand(session, team_id)
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    response = await client.post("/byra/brand/logo", **upload(svg, "image/png"))
    assert response.status_code == 400
    assert response.json() == {"error": "Otillåten filtyp. Tillåtna: PNG, JPG, WebP."}
    assert logo_files(team_id) == []


# ── /clients ─────────────────────────────────────────────────────────────────────────────────────────────────


class TestClients:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/clients")).status_code == 401

  async def test_returns_403_for_a_user_without_a_byra_team(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.get("/clients")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    assert response.json()["error"]["message"] == "Klientlistan är endast tillgänglig för byråteam."

  async def test_aggregates_one_urgency_sorted_row_per_client_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, deadline_days: None
  ) -> None:
    team_id = await byra_team(session, user, role="admin")
    c1 = await make_company(session, user, name="Alpha AB", active=False, team_id=team_id)
    c2 = await make_company(session, user, name="Beta AB", active=False, team_id=team_id)
    await session.execute(text("UPDATE companies SET org_number = '5560125790' WHERE id = :c"), {"c": c1})
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, company_name) VALUES (:c, :u, 'Alpha Redovisning AB')"), {"c": c1, "u": user.id}
    )
    # Unbooked transactions (the canonical predicate): three for c1, one for c2.
    for company_id, count in ((c1, 3), (c2, 1)):
      for _ in range(count):
        await insert_transaction(session, company_id, user.id)
    # An inbox item whose document became nothing yet, and that document still unlinked.
    seeded_c1 = Seeded(user.id, c1, await insert_fiscal_period(session, user.id, c1))
    document_id = await insert_document(session, seeded_c1, None)
    await session.execute(
      text("INSERT INTO invoice_inbox_items (company_id, user_id, document_id) VALUES (:c, :u, :d)"), {"c": c1, "u": user.id, "d": document_id}
    )
    # c2 has an overdue deadline; c1 a posted verifikat.
    due = (date.today() - timedelta(days=5)).isoformat()
    await session.execute(
      text("""
        INSERT INTO deadlines (company_id, user_id, title, due_date, tax_deadline_type, status, is_completed)
        VALUES (:c, :u, 'Momsdeklaration', CAST(CAST(:d AS text) AS date), 'vat_declaration', 'overdue', false)
      """),
      {"c": c2, "u": user.id, "d": due},
    )
    await insert_posted_journal_entry(session, seeded_c1, voucher_number=1, entry_date=date(2026, 7, 15))

    response = await client.get("/clients")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["team"] == {"id": str(team_id), "name": "Siffra"}
    assert data["role"] == "admin"
    # Urgency sort: c2 (overdue deadline) before c1 (bigger unbooked pile).
    assert [c["companyId"] for c in data["clients"]] == [str(c2), str(c1)]
    first, second = data["clients"]
    assert (first["name"], first["unbookedCount"], first["inboxCount"], first["lastBookedDate"]) == ("Beta AB", 1, 0, None)
    assert (first["nextDeadline"]["urgency"], first["nextDeadline"]["dueDate"]) == ("overdue", due)
    # The company_settings display name wins over the frozen companies.name.
    assert second == {
      "companyId": str(c1),
      "name": "Alpha Redovisning AB",
      "orgNumber": "5560125790",
      "unbookedCount": 3,
      "inboxCount": 1,
      "nextDeadline": None,
      "lastBookedDate": "2026-07-15",
    }

  async def test_returns_an_empty_client_list_for_a_byra_without_companies(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await byra_team(session, user, role="member")
    response = await client.get("/clients")
    assert response.status_code == 200
    assert response.json()["data"]["role"] == "member"
    assert response.json()["data"]["clients"] == []


class TestClientsLanding:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/clients/landing")).status_code == 401

  async def test_returns_the_helper_destination_passing_the_forwarded_host_and_user(
    self, client: httpx.AsyncClient, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls: list[tuple[UUID, str]] = []

    async def destination(session: AsyncSession, user_id: UUID, host: str) -> str:
      calls.append((user_id, host))
      return "/clients"

    monkeypatch.setattr(team_endpoints.landing, "resolve_landing_destination", destination)
    response = await client.get("/clients/landing", headers={"x-forwarded-host": "app.brand-f.se"})
    assert response.status_code == 200
    assert response.json() == {"data": {"destination": "/clients"}}
    assert calls == [(user.id, "app.brand-f.se")]

  async def test_prefers_the_host_the_spa_names_over_the_request_host(self, client: httpx.AsyncClient, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    # Fortknox: the SPA calls the API cross-origin, so the request's own host is the API's; the web helper names the
    # brand host it is served on (as GET /brand takes ?host=).
    calls: list[tuple[UUID, str]] = []

    async def destination(session: AsyncSession, user_id: UUID, host: str) -> str:
      calls.append((user_id, host))
      return "/"

    monkeypatch.setattr(team_endpoints.landing, "resolve_landing_destination", destination)
    response = await client.get("/clients/landing", params={"host": "app.brand-f.se"}, headers={"x-forwarded-host": "api.fortknox.example"})
    assert response.status_code == 200
    assert response.json() == {"data": {"destination": "/"}}
    assert calls == [(user.id, "app.brand-f.se")]


# ── /clients/signup-access ───────────────────────────────────────────────────────────────────────────────────


@dataclass
class ByraBrand:
  team_id: UUID
  brand_id: UUID
  entries: list[UUID] = field(default_factory=list)


async def byra_with_brand(session: AsyncSession, user: User, role: str = "owner") -> ByraBrand:
  team_id = await byra_team(session, user, role=role)
  return ByraBrand(team_id, await insert_brand(session, team_id))


async def allowlist(session: AsyncSession, brand_id: UUID) -> list[str]:
  return [r.email for r in (await session.execute(text("SELECT email FROM brand_signup_allowlist WHERE brand_id = :b ORDER BY email"), {"b": brand_id})).all()]


class TestSignupAccess:
  async def test_401s_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/clients/signup-access")).status_code == 401

  async def test_403s_for_non_byra_users(self, client: httpx.AsyncClient) -> None:
    response = await client.get("/clients/signup-access")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"

  async def test_404s_when_the_team_has_no_brand(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await byra_team(session, user)
    response = await client.get("/clients/signup-access")
    assert response.status_code == 404
    assert response.json()["error"] == {
      "code": "NOT_FOUND",
      "message": "Byrån har ingen egen domän ännu.",
      "message_en": "The byrå has no white-label domain yet.",
    }

  async def test_returns_mode_role_and_entries(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    b = await byra_with_brand(session, user)
    await session.execute(text("INSERT INTO brand_signup_allowlist (brand_id, email, note) VALUES (:b, 'kund@example.com', 'VD')"), {"b": b.brand_id})
    response = await client.get("/clients/signup-access")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["brand"] == {"domain": "app.siffra.test", "appName": "Siffra", "signupMode": "invite_only"}
    assert data["role"] == "owner"
    assert [e["email"] for e in data["entries"]] == ["kund@example.com"]

  async def test_patch_403s_for_plain_members(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    b = await byra_with_brand(session, user, role="member")
    response = await client.patch("/clients/signup-access", json={"signup_mode": "open"})
    assert response.status_code == 403
    assert (await brand_values(session, b.team_id)).signup_mode == "invite_only"

  async def test_patch_400s_on_an_unknown_mode(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await byra_with_brand(session, user)
    assert (await client.patch("/clients/signup-access", json={"signup_mode": "wide_open"})).status_code == 400

  async def test_patch_flips_the_mode(self, client: httpx.AsyncClient, session: AsyncSession, user: User, cache_clears: list[bool]) -> None:
    b = await byra_with_brand(session, user)
    response = await client.patch("/clients/signup-access", json={"signup_mode": "open"})
    assert response.status_code == 200
    assert response.json() == {"data": {"signupMode": "open"}}
    assert (await brand_values(session, b.team_id)).signup_mode == "open"
    assert cache_clears == [True]

  async def test_post_adds_a_lowercased_entry(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    b = await byra_with_brand(session, user)
    response = await client.post("/clients/signup-access", json={"email": "  NY@Example.com ", "note": "VD"})
    assert response.status_code == 200
    assert response.json()["data"]["email"] == "ny@example.com"
    assert response.json()["data"]["note"] == "VD"
    assert await allowlist(session, b.brand_id) == ["ny@example.com"]

  async def test_post_never_writes_a_team_role(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    """brand_signup_allowlist_insert (20261103231023): the cockpit's rows keep team_role NULL; only ops sets it."""
    b = await byra_with_brand(session, user)
    response = await client.post("/clients/signup-access", json={"email": "agare@example.com", "team_role": "owner", "teamRole": "owner"})
    assert response.status_code == 200
    roles = (await session.execute(text("SELECT team_role FROM brand_signup_allowlist WHERE brand_id = :b"), {"b": b.brand_id})).scalars().all()
    assert roles == [None]

  async def test_post_409s_on_a_duplicate_email(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    b = await byra_with_brand(session, user)
    await session.execute(text("INSERT INTO brand_signup_allowlist (brand_id, email) VALUES (:b, 'ny@example.com')"), {"b": b.brand_id})
    response = await client.post("/clients/signup-access", json={"email": "ny@example.com"})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "CONFLICT"

  async def test_post_400s_on_an_invalid_email(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await byra_with_brand(session, user)
    assert (await client.post("/clients/signup-access", json={"email": "inte-en-adress"})).status_code == 400

  async def test_delete_removes_scoped_to_the_brand(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    b = await byra_with_brand(session, user)
    other_team = await new_team(session, user, kind="byra", role="member", name="Annan")
    other_brand = await insert_brand(session, other_team, domain="app.annan.test")
    entry = (
      await session.execute(text("INSERT INTO brand_signup_allowlist (brand_id, email) VALUES (:b, 'a@example.com') RETURNING id"), {"b": b.brand_id})
    ).scalar_one()
    foreign = (
      await session.execute(text("INSERT INTO brand_signup_allowlist (brand_id, email) VALUES (:b, 'b@example.com') RETURNING id"), {"b": other_brand})
    ).scalar_one()
    response = await client.request("DELETE", "/clients/signup-access", json={"id": str(entry)})
    assert response.status_code == 200
    assert response.json() == {"data": {"removed": str(entry)}}
    assert await allowlist(session, b.brand_id) == []
    # An id of another brand's entry removes nothing.
    assert (await client.request("DELETE", "/clients/signup-access", json={"id": str(foreign)})).status_code == 200
    assert await allowlist(session, other_brand) == ["b@example.com"]


class TestSignupAccessWriteGate:
  """brand_signup_allowlist_insert/_delete: only the brand team's owner or admin writes the allowlist (tenancy gate)."""

  async def test_post_403s_for_plain_members(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    b = await byra_with_brand(session, user, role="member")
    response = await client.post("/clients/signup-access", json={"email": "ny@example.com"})
    assert response.status_code == 403
    assert await allowlist(session, b.brand_id) == []

  async def test_delete_403s_for_plain_members(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    b = await byra_with_brand(session, user, role="member")
    entry = (
      await session.execute(text("INSERT INTO brand_signup_allowlist (brand_id, email) VALUES (:b, 'kvar@example.com') RETURNING id"), {"b": b.brand_id})
    ).scalar_one()
    response = await client.request("DELETE", "/clients/signup-access", json={"id": str(entry)})
    assert response.status_code == 403
    assert await allowlist(session, b.brand_id) == ["kvar@example.com"]

  async def test_another_byras_brand_is_out_of_reach(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    # The caller's own byrå has a brand; another byrå's allowlist entry cannot be removed through it.
    await byra_with_brand(session, user)
    other_owner = await insert_user(session)
    other = await new_team(session, other_owner, kind="byra", name="Annan")
    other_brand = await insert_brand(session, other, domain="app.annan.test")
    entry = (
      await session.execute(text("INSERT INTO brand_signup_allowlist (brand_id, email) VALUES (:b, 'annan@example.com') RETURNING id"), {"b": other_brand})
    ).scalar_one()
    listed = (await client.get("/clients/signup-access")).json()["data"]["entries"]
    assert [e["email"] for e in listed] == []
    assert (await client.request("DELETE", "/clients/signup-access", json={"id": str(entry)})).status_code == 200
    assert await allowlist(session, other_brand) == ["annan@example.com"]
