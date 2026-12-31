"""GET /inkorg/page, the server half of Accounted's /inkorg route (src/app/(dashboard)/inkorg/page.tsx,
documents.web.01), with the /inkorg cases of src/app/(dashboard)/__tests__/inbox-routes.test.ts.

The TS walked both inbox addresses through their real route functions. The /inkorg address answers here: what the
endpoint says the page decided (the web route turns `no_extension` into its not-found page, any other reason into
the workspace's address, None into the page; apps/web/src/routes/_app/-inkorg-route.test.ts). The workspace
address (/e/general/invoice-inbox) is the workspace module's route (workspace.web.01): its
cases run in tests/workspace/test_extension_page_route.py. As in the TS, hasCapability and getExtensionDefinition are faked and INKORG_V2_COMPANY_IDS is set
per case; the settings row, the capabilities and the legal form are read from the migrated database.
"""

import itertools
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from api.companies.modules import capabilities as capabilities_module
from api.documents import inbox_page, inkorg_endpoints, repository
from api.settings import settings
from api.tests.documents.conftest import anonymous
from api.tests.fixtures.pg import Seeded
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BOTH = (True, False)
EVERY_CASE = [{"in_rollout": r, "extension_exists": e, "sandbox": s, "capability": c} for r, e, s, c in itertools.product(BOTH, BOTH, BOTH, BOTH)]


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  definition = MagicMock(return_value={"sector": "general", "slug": "invoice-inbox"})
  capability = AsyncMock(return_value=True)
  monkeypatch.setattr(inbox_page, "get_extension_definition", definition)
  monkeypatch.setattr(inbox_page, "has_capability", capability)
  return {"definition": definition, "capability": capability, "env": monkeypatch}


async def settings_row(session: AsyncSession, tenant: Seeded, **values: Any) -> None:
  """The company's settings row with these values (the seed inserts none)."""
  cols = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  sets = ", ".join(f"{k} = EXCLUDED.{k}" for k in values)
  await session.execute(
    text(f"INSERT INTO company_settings (company_id, user_id, {cols}) VALUES (:c, :u, {params}) ON CONFLICT (company_id) DO UPDATE SET {sets}"),
    {"c": tenant.company_id, "u": tenant.user_id, **values},
  )


async def arrange(session: AsyncSession, tenant: Seeded, fakes: dict[str, Any], case: dict[str, bool]) -> None:
  fakes["env"].setattr(settings, "INKORG_V2_COMPANY_IDS", str(tenant.company_id) if case["in_rollout"] else "company-2")
  fakes["definition"].return_value = {"sector": "general", "slug": "invoice-inbox"} if case["extension_exists"] else None
  fakes["capability"].return_value = case["capability"]
  await settings_row(session, tenant, is_sandbox=case["sandbox"])


def expected_why(case: dict[str, bool]) -> str | None:
  """What a company in this case gets at /inkorg. The inbox is open on every plan, so the capability never changes
  the answer; the sandbox stays locked."""
  if not case["in_rollout"]:
    return "outside_rollout"
  if not case["extension_exists"]:
    return "no_extension"
  if case["sandbox"]:
    return "sandbox_lock"
  return None


class Recorder:
  def __init__(self, inner: Any) -> None:
    self.calls = 0
    self.inner = inner

  async def __call__(self, *args: Any, **kwargs: Any) -> Any:
    self.calls += 1
    return await self.inner(*args, **kwargs)


class TestInboxAddresses:
  async def test_walks_all_sixteen_cases_of_the_rule(self) -> None:
    assert len(EVERY_CASE) == 16

  @pytest.mark.parametrize("case", EVERY_CASE, ids=lambda c: "-".join(f"{k}={v}" for k, v in c.items()))
  async def test_a_request_for_inkorg_arrives_at_the_companys_inbox(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, fakes: dict[str, Any], case: dict[str, bool]
  ) -> None:
    await arrange(session, tenant, fakes, case)
    res = await client.get("/inkorg/page")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["why"] == expected_why(case)
    # Only the new page carries what the company can start.
    assert (data["startable"] is not None) == (expected_why(case) is None)
    fakes["capability"].assert_not_called()

  async def test_still_sends_a_signed_out_visitor_to_the_login_page_first(self, app: FastAPI, tenant: Seeded, fakes: dict[str, Any]) -> None:
    fakes["env"].setattr(settings, "INKORG_V2_COMPANY_IDS", str(tenant.company_id))
    assert (await anonymous(app, "GET", "/inkorg/page")).status_code == 401
    fakes["capability"].assert_not_called()

  async def test_outside_the_rollout_inkorg_reads_nothing(self, client: httpx.AsyncClient, tenant: Seeded, fakes: dict[str, Any]) -> None:
    fakes["env"].setattr(settings, "INKORG_V2_COMPANY_IDS", "company-2")
    settings_read = Recorder(repository.read_dashboard_settings)
    capabilities_read = Recorder(capabilities_module.load_company_capabilities)
    fakes["env"].setattr(repository, "read_dashboard_settings", settings_read)
    fakes["env"].setattr(inkorg_endpoints, "load_company_capabilities", capabilities_read)
    res = await client.get("/inkorg/page")
    assert res.json()["data"] == {"why": "outside_rollout", "startable": None, "owner_account": None}
    assert (settings_read.calls, capabilities_read.calls) == (0, 0)
    fakes["capability"].assert_not_called()

  async def test_a_company_in_the_rollout_without_the_ai_capability_opens_the_new_page(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, fakes: dict[str, Any]
  ) -> None:
    await arrange(session, tenant, fakes, {"in_rollout": True, "extension_exists": True, "sandbox": False, "capability": False})
    assert (await client.get("/inkorg/page")).json()["data"]["why"] is None


class TestWhatTheNewPageMayStart:
  """Fortknox-only: inkorgCompany over the reads the page made (lib/inkorg/startable.ts, tested on its own in
  test_inkorg_startable.py); here the reads themselves."""

  async def test_an_aktiebolag_on_accrual_with_every_package_on(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, fakes: dict[str, Any]
  ) -> None:
    fakes["env"].setattr(settings, "INKORG_V2_COMPANY_IDS", str(tenant.company_id))
    await settings_row(session, tenant, entity_type="aktiebolag", accounting_method="accrual")
    data = (await client.get("/inkorg/page")).json()["data"]
    assert data == {
      "why": None,
      "startable": {"supplier_invoices": True, "expenses": True, "sole_trader": False, "cash_method": False},
      "owner_account": None,
    }

  async def test_an_enskild_firma_on_the_cash_method_books_private_payments_to_2018(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, fakes: dict[str, Any]
  ) -> None:
    fakes["env"].setattr(settings, "INKORG_V2_COMPANY_IDS", str(tenant.company_id))
    await session.execute(text("UPDATE companies SET entity_type = 'enskild_firma' WHERE id = :c"), {"c": tenant.company_id})
    await settings_row(session, tenant, entity_type="enskild_firma", accounting_method="cash")
    data = (await client.get("/inkorg/page")).json()["data"]
    assert data["startable"]["sole_trader"] is True
    assert data["startable"]["cash_method"] is True
    assert data["owner_account"] == "2018"

  async def test_a_failed_capability_read_counts_every_package_on(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, fakes: dict[str, Any]
  ) -> None:
    fakes["env"].setattr(settings, "INKORG_V2_COMPANY_IDS", str(tenant.company_id))

    async def failing(*_args: Any, **_kwargs: Any) -> Any:
      raise RuntimeError("capabilities unavailable")

    fakes["env"].setattr(inkorg_endpoints, "load_company_capabilities", failing)
    data = (await client.get("/inkorg/page")).json()["data"]
    assert data["why"] is None
    assert data["startable"]["supplier_invoices"] is True
    assert data["startable"]["expenses"] is True

  async def test_reads_the_capabilities_without_the_obligation_probe(self, client: httpx.AsyncClient, tenant: Seeded, fakes: dict[str, Any]) -> None:
    fakes["env"].setattr(settings, "INKORG_V2_COMPANY_IDS", str(tenant.company_id))
    seen: list[dict[str, Any]] = []

    async def recording(*args: Any, **kwargs: Any) -> Any:
      seen.append(kwargs)
      return await capabilities_module.load_company_capabilities(*args, **kwargs)

    fakes["env"].setattr(inkorg_endpoints, "load_company_capabilities", recording)
    assert (await client.get("/inkorg/page")).status_code == 200
    assert seen == [{"obligations": False}]
