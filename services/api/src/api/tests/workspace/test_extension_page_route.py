"""GET /e/{sector}/{slug}, the server half of Accounted's extension workspace page, with the workspace cases of
src/app/(dashboard)/__tests__/inbox-routes.test.ts.

The TS walked the two inbox addresses, /inkorg and /e/general/invoice-inbox, through their real route functions. Here
both real endpoints are asked, and `request` says what the web route makes of each answer (lib/inkorg/page-route.ts
inkorgRouteOutcome and routes/_app/e/$sector/$slug.tsx). As in the TS, hasCapability and getExtensionDefinition are
faked and INKORG_V2_COMPANY_IDS is set per case. The /inkorg halves alone are tests/documents/test_inkorg_page_route.py.
"""

import itertools
from collections.abc import Mapping
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import httpx
import pytest
from api.companies import entitlement_keys
from api.documents import inbox_page, repository
from api.settings import settings
from api.tests.fixtures.pg import Seeded
from api.tests.workspace.conftest import anonymous, set_role, settings_row
from api.workspace import extension_page
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NEW_PAGE = "/inkorg"
WORKSPACE = "/e/general/invoice-inbox"
BOTH = (True, False)
EVERY_CASE = [{"in_rollout": r, "extension_exists": e, "sandbox": s, "capability": c} for r, e, s, c in itertools.product(BOTH, BOTH, BOTH, BOTH)]
SHOWN = {"workspace": "workspace", "sandbox_lock": "sandbox lock", "paywall": "paywall", "not_found": "not found"}


class World:
  def __init__(self, monkeypatch: pytest.MonkeyPatch, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    self.patch, self.client, self.session, self.tenant = monkeypatch, client, session, tenant
    self.extension_exists = True
    self.capability = AsyncMock(return_value=True)
    self.settings_reads = AsyncMock(side_effect=repository.read_dashboard_settings)
    for module in (inbox_page, extension_page):
      monkeypatch.setattr(module, "get_extension_definition", self.definition)
      monkeypatch.setattr(module, "has_capability", self.capability)
    monkeypatch.setattr(repository, "read_dashboard_settings", self.settings_reads)

  def definition(self, sector: str, slug: str) -> dict[str, Any] | None:
    if slug == "invoice-inbox" and not self.extension_exists:
      return None
    return {"sector": sector, "slug": slug, "name": slug, "description": slug, "icon": "Inbox"}

  async def arrange(self, *, in_rollout: bool = True, extension_exists: bool = True, sandbox: bool = False, capability: bool = True) -> None:
    self.rollout(str(self.tenant.company_id) if in_rollout else "company-2")
    self.extension_exists = extension_exists
    self.capability.return_value = capability
    await settings_row(self.session, self.tenant, is_sandbox=sandbox)

  def rollout(self, ids: str) -> None:
    self.patch.setattr(settings, "INKORG_V2_COMPANY_IDS", ids)

  async def request(self, address: str) -> dict[str, str]:
    """One request to one address: what the route shows, or where it sends the request."""
    if urlsplit(address).path == NEW_PAGE:
      response = await self.client.get("/inkorg/page")
      body = response.json()
      if response.status_code == 400 and body["error"]["code"] == "COMPANY_CONTEXT_MISSING":
        return {"to": WORKSPACE}
      why = body["data"]["why"]
      return {"shown": "new inbox"} if why is None else {"shown": "not found"} if why == "no_extension" else {"to": WORKSPACE}
    response = await self.client.get(address)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    if data["shown"] == "redirect":
      return {"to": data["href"]}
    assert (data["definition"] is None) == (data["shown"] == "not_found")
    return {"shown": SHOWN[data["shown"]]}

  async def follow(self, start: str) -> tuple[list[str], str]:
    """A request followed through its redirects: every address it passed and what the last one showed."""
    trail = [start]
    for _hop in range(6):
      answer = await self.request(trail[-1])
      if "shown" in answer:
        return trail, answer["shown"]
      trail.append(answer["to"])
    raise AssertionError(f"The request never arrived: {' -> '.join(trail)}")


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> World:
  return World(monkeypatch, client, session, tenant)


def inbox_of(case: Mapping[str, bool]) -> tuple[str | None, str]:
  """What a company in this case sees as its inbox (None: either address says so itself). The inbox is open on every
  plan, so the capability never changes the answer; the sandbox stays locked."""
  if not case["extension_exists"]:
    return (None if case["in_rollout"] else WORKSPACE), "not found"
  if case["sandbox"]:
    return WORKSPACE, "sandbox lock"
  return (NEW_PAGE, "new inbox") if case["in_rollout"] else (WORKSPACE, "workspace")


def case_id(case: Mapping[str, bool]) -> str:
  return "-".join(f"{k}={v}" for k, v in case.items())


class TestTheTwoInboxAddresses:
  @pytest.mark.parametrize("start", [NEW_PAGE, WORKSPACE])
  @pytest.mark.parametrize("case", EVERY_CASE, ids=case_id)
  async def test_a_request_arrives_after_at_most_one_redirect(self, world: World, case: dict[str, bool], start: str) -> None:
    await world.arrange(**case)
    trail, shown = await world.follow(start)
    address, inbox = inbox_of(case)
    assert len(trail) <= 2, " -> ".join(trail)
    assert shown == inbox
    assert trail[-1] == (address or start)
    assert len(set(trail)) == len(trail)

  @pytest.mark.parametrize("case", EVERY_CASE, ids=case_id)
  async def test_the_two_addresses_never_redirect_to_each_other(self, world: World, case: dict[str, bool]) -> None:
    await world.arrange(**case)
    assert not ("to" in await world.request(NEW_PAGE) and "to" in await world.request(WORKSPACE))


class TestTheWorkspaceOfACompanyOnTheNewPage:
  async def test_redirects_to_inkorg(self, world: World) -> None:
    await world.arrange()
    assert await world.request(WORKSPACE) == {"to": "/inkorg"}

  async def test_carries_the_document_the_view_and_the_way_back_and_drops_every_other_parameter(self, world: World) -> None:
    await world.arrange()
    assert await world.request(f"{WORKSPACE}?fokus=item-1") == {"to": "/inkorg?fokus=item-1"}
    assert await world.request(f"{WORKSPACE}?utm_source=mail&view=missing&item=item-9") == {"to": "/inkorg?view=missing"}
    sent = await world.request(f"{WORKSPACE}?tillbaka=%2Fatt-bokfora%3Ffilter%3Datt-matcha&fokus=item-1&fokus=item-2&ref=x")
    assert sent == {"to": "/inkorg?fokus=item-1&tillbaka=%2Fatt-bokfora%3Ffilter%3Datt-matcha"}
    # The address it is sent to opens the new page, with nothing left to redirect.
    assert await world.follow(f"{WORKSPACE}?fokus=item-1") == ([f"{WORKSPACE}?fokus=item-1", "/inkorg?fokus=item-1"], "new inbox")

  async def test_still_sends_a_signed_out_visitor_to_the_login_page_first(self, app: FastAPI, world: World) -> None:
    await world.arrange()
    assert (await anonymous(app, WORKSPACE)).status_code == 401
    world.capability.assert_not_called()

  async def test_leaves_another_extensions_workspace_where_it_is_and_asks_nothing_about_the_inbox(self, world: World) -> None:
    await world.arrange()
    assert await world.request("/e/general/arcim-migration?fokus=item-1") == {"shown": "workspace"}
    world.capability.assert_not_called()
    world.settings_reads.assert_not_called()


class TestTheWorkspaceOfEveryOtherCompany:
  async def test_opens_without_a_capability_read_whatever_its_address_carries(self, world: World) -> None:
    await world.arrange(in_rollout=False, capability=False)
    assert await world.request(f"{WORKSPACE}?fokus=item-1") == {"shown": "workspace"}
    world.capability.assert_not_called()

  async def test_no_company_is_no_rollout(self, world: World) -> None:
    await world.arrange()
    world.rollout("*")
    await world.session.execute(text("DELETE FROM company_members WHERE user_id = :u"), {"u": world.tenant.user_id})
    await world.session.execute(text("UPDATE user_preferences SET active_company_id = NULL WHERE user_id = :u"), {"u": world.tenant.user_id})
    assert await world.request(NEW_PAGE) == {"to": WORKSPACE}
    assert await world.request(WORKSPACE) == {"shown": "workspace"}
    world.capability.assert_not_called()

  async def test_a_company_the_new_page_sends_back_stays_on_the_workspace(self, world: World) -> None:
    await world.arrange(sandbox=True)
    assert await world.follow(NEW_PAGE) == ([NEW_PAGE, WORKSPACE], "sandbox lock")
    assert await world.follow(WORKSPACE) == ([WORKSPACE], "sandbox lock")

  async def test_without_the_ai_capability_the_new_page_still_opens(self, world: World) -> None:
    await world.arrange(capability=False)
    assert await world.follow(NEW_PAGE) == ([NEW_PAGE], "new inbox")
    assert await world.follow(WORKSPACE) == ([WORKSPACE, NEW_PAGE], "new inbox")


class TestTheGates:
  """What Accounted's page does besides, which its suite does not cover."""

  async def test_an_invoicer_goes_to_the_invoices_before_any_read(self, world: World) -> None:
    await world.arrange()
    await set_role(world.session, world.tenant, "invoicer")
    assert await world.request(WORKSPACE) == {"to": "/invoices"}
    world.settings_reads.assert_not_called()

  @pytest.mark.parametrize(("sandbox", "capability", "shown"), [(True, True, "sandbox lock"), (False, False, "paywall"), (False, True, "workspace")])
  async def test_an_extension_that_needs_a_capability(self, world: World, sandbox: bool, capability: bool, shown: str) -> None:
    await world.arrange(sandbox=sandbox, capability=capability)
    world.patch.setitem(entitlement_keys.EXTENSION_REQUIRED_CAPABILITY, "general/shopify", "ai")
    assert await world.request("/e/general/shopify") == {"shown": shown}

  async def test_an_unknown_extension_is_not_found(self, world: World) -> None:
    await world.arrange()
    world.patch.setattr(extension_page, "get_extension_definition", lambda _sector, _slug: None)
    assert await world.request("/e/general/nothing") == {"shown": "not found"}
