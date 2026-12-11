"""GET /settings/anpassa, the server half of Accounted's src/app/(dashboard)/settings/anpassa/page.tsx (tenancy.web.08),
and switchOnRefusal (src/lib/operations/packages.ts), which the page reads per package and agent's copy-ahead keeps.

Accounted has no test file for the page; these pin what the page computed: the profile's names, one entry per package
in PACKAGES order with switchedOff from the two off reasons, the open obligations and the refusal code of a switch.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.agent import service as agent
from api.common import commitments_switch
from api.companies import company_policy_endpoints as endpoints
from api.companies.modules.capabilities import CapabilityLoadError
from api.tests.tenancy.test_settings_core_routes import anonymous
from fastapi import FastAPI


def _package(pkg_id: str, *, reasons: list[str] | None = None, switchable: bool = True, obligations: list[str] | None = None) -> dict[str, Any]:
  return {
    "id": pkg_id,
    "name": pkg_id,
    "name_sv": f"Paket {pkg_id}",
    "switchable": switchable,
    "modules": [],
    "availability": "off" if reasons else "on",
    "reasons": reasons or [],
    "open_obligations": obligations or [],
  }


def _capabilities(packages: list[dict[str, Any]], modules: list[dict[str, Any]] | None = None) -> dict[str, Any]:
  return {
    "jurisdiction": "SE",
    "ledger_currency": "SEK",
    "profile": {"id": "standard", "version": 1, "name": "Standard (everything on)", "name_sv": "Standard (allt på)"},
    "packages": packages,
    "modules": modules or [],
  }


class TestSwitchOnRefusal:
  def test_an_unknown_package_is_not_switchable(self) -> None:
    assert agent.switch_on_refusal(_capabilities([]), "nope") == {"code": "PACKAGE_NOT_SWITCHABLE", "messageSv": "Paketet finns inte."}

  def test_the_country_refuses_first(self) -> None:
    caps = _capabilities([_package("bank", reasons=["unsupported_country", "needs_plan"])])
    assert agent.switch_on_refusal(caps, "bank") == {"code": "PACKAGE_NOT_IN_COUNTRY", "messageSv": "Paket bank finns inte för företag i det här landet."}

  def test_the_legal_form_refuses_through_a_module_of_the_package(self) -> None:
    modules = [
      {"id": "salary", "package": "payroll", "reasons": ["unsupported_legal_form"]},
      {"id": "assets", "package": "assets", "reasons": ["unsupported_legal_form"]},
    ]
    caps = _capabilities([_package("payroll"), _package("assets")], modules)
    payroll = agent.switch_on_refusal(caps, "payroll")
    assert payroll is not None and payroll["code"] == "PACKAGE_NOT_FOR_LEGAL_FORM"
    assert payroll["messageSv"].startswith("Lön är inte påslaget för den här bolagsformen.")
    assert agent.switch_on_refusal(caps, "assets") == {
      "code": "PACKAGE_NOT_FOR_LEGAL_FORM",
      "messageSv": "Paket assets är inte tillgängligt för företagets bolagsform.",
    }

  def test_the_plan_refuses_last_and_an_offered_package_is_not_refused(self) -> None:
    caps = _capabilities([_package("expenses", reasons=["needs_plan"]), _package("bank", reasons=["turned_off_by_company"])])
    assert agent.switch_on_refusal(caps, "expenses") == {"code": "PACKAGE_NOT_IN_PLAN", "messageSv": "Paket expenses ingår inte i företagets abonnemang."}
    assert agent.switch_on_refusal(caps, "bank") is None


@pytest.mark.asyncio
class TestAnpassaPage:
  async def test_401_without_a_session(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/settings/anpassa")).status_code == 401

  async def test_answers_every_package_of_the_active_company(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    # The commitments rollout reads platform's env switch, a PortStub until it lands (as test_module_capabilities).
    monkeypatch.setattr(commitments_switch, "commitments_enabled_for", lambda company_id: False)
    response = await client.get("/settings/anpassa")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["profileNameSv"] == "Standard (allt på)"
    assert isinstance(data["profileName"], str) and data["profileName"]
    ids = [pkg["id"] for pkg in data["packages"]]
    assert "bookkeeping" in ids and set(agent.SWITCHABLE_PACKAGE_IDS) <= set(ids)
    bookkeeping = next(pkg for pkg in data["packages"] if pkg["id"] == "bookkeeping")
    assert bookkeeping["switchable"] is False and bookkeeping["switchOnBlocked"] is None
    for pkg in data["packages"]:
      assert set(pkg) == {"id", "switchable", "availability", "switchedOff", "openObligations", "switchOnBlocked"}

  async def test_maps_each_package_as_the_page_did(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    caps = _capabilities(
      [
        _package("bookkeeping", switchable=False, reasons=["needs_plan"]),
        _package("bank", reasons=["turned_off_by_company"], obligations=["unmatched_bank_lines"]),
        _package("payroll", reasons=["off_in_profile", "needs_plan"]),
        _package("assets"),
      ]
    )
    seen: list[Any] = []

    async def fake(session: Any, company_id: Any, **kwargs: Any) -> dict[str, Any]:
      seen.append(company_id)
      return caps

    monkeypatch.setattr(endpoints, "load_company_capabilities", fake)
    data = (await client.get("/settings/anpassa")).json()["data"]
    assert seen == [company]
    assert data == {
      "profileNameSv": "Standard (allt på)",
      "profileName": "Standard (everything on)",
      "packages": [
        {"id": "bookkeeping", "switchable": False, "availability": "off", "switchedOff": False, "openObligations": [], "switchOnBlocked": None},
        {"id": "bank", "switchable": True, "availability": "off", "switchedOff": True, "openObligations": ["unmatched_bank_lines"], "switchOnBlocked": None},
        {"id": "payroll", "switchable": True, "availability": "off", "switchedOff": True, "openObligations": [], "switchOnBlocked": "PACKAGE_NOT_IN_PLAN"},
        {"id": "assets", "switchable": True, "availability": "on", "switchedOff": False, "openObligations": [], "switchOnBlocked": None},
      ],
    }

  async def test_a_failed_capability_read_answers_no_packages(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(session: Any, company_id: Any, **kwargs: Any) -> Any:
      raise CapabilityLoadError("Failed to load company")

    monkeypatch.setattr(endpoints, "load_company_capabilities", fail)
    response = await client.get("/settings/anpassa")
    assert response.status_code == 200
    assert response.json() == {"data": {"profileNameSv": "", "profileName": "", "packages": None}}
