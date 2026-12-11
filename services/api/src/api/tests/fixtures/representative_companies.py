"""Representative companies for the "no visible change" snapshots: the port of Accounted's
tests/fixtures/representative-companies.ts.

The snapshots are the menu (src/lib/navigation/__tests__/menu-snapshot.test.ts), MCP's tools/list and briefing
(src/extensions/general/mcp-server/__tests__/capabilities-snapshot.test.ts) and the v1 capabilities response
(src/app/api/v1/companies/[companyId]/capabilities/__tests__/published-snapshot.test.ts).

Each company is described by its database rows only, so the snapshots run the production read path end to end and the
test code never has to change when the code behind it does: a snapshot that moves is a visible change.
"""

from dataclasses import dataclass
from typing import Any, TypedDict

from api.companies.entitlement_keys import PAID_CAPABILITIES


class CompanyRow(TypedDict):
  entity_type: str
  jurisdiction: str
  ledger_currency: str
  team_id: str | None
  archived_at: str | None


class CompanySettingsRow(TypedDict):
  entity_type: str
  pays_salaries: bool | None
  dimensions_enabled: bool
  sales_orders_enabled: bool
  quotes_enabled: bool
  mileage_enabled: bool
  accounting_method: str
  company_name: str


class GrantRow(TypedDict):
  capability_key: str
  expires_at: str | None
  source: str
  team_id: str | None


class NavFlags(TypedDict):
  has_webshop: bool
  has_mileage_trips: bool


@dataclass(frozen=True)
class RepresentativeCompany:
  name: str
  id: str
  companies: CompanyRow
  company_settings: CompanySettingsRow
  # capability_grants rows that apply (company_capability_grant_rows).
  grants: list[GrantRow]
  # company_capability_config rows with enabled = false.
  disabled_config_keys: list[str]
  subscription: dict[str, str] | None
  nav_flags: NavFlags
  has_expense_claims: bool
  has_pos_connection: bool


FAR_FUTURE = "2099-01-01T00:00:00Z"
LONG_AGO = "2020-01-01T00:00:00Z"


def _grant(key: str, source: str, expires_at: str | None) -> GrantRow:
  return {"capability_key": key, "expires_at": expires_at, "source": source, "team_id": None}


def _all_paid() -> list[GrantRow]:
  return [_grant(key, "stripe", None) for key in PAID_CAPABILITIES]


def _settings(entity_type: str, **overrides: Any) -> CompanySettingsRow:
  row: CompanySettingsRow = {
    "entity_type": entity_type,
    "pays_salaries": None,
    "dimensions_enabled": False,
    "sales_orders_enabled": False,
    "quotes_enabled": True,
    "mileage_enabled": False,
    "accounting_method": "accrual",
    "company_name": "Representative",
  }
  return {**row, **overrides}  # type: ignore[typeddict-item]


def _company(entity_type: str, archived_at: str | None = None) -> CompanyRow:
  return {"entity_type": entity_type, "jurisdiction": "SE", "ledger_currency": "SEK", "team_id": None, "archived_at": archived_at}


def _no_nav() -> NavFlags:
  return {"has_webshop": False, "has_mileage_trips": False}


REPRESENTATIVE_COMPANIES: tuple[RepresentativeCompany, ...] = (
  RepresentativeCompany(
    name="aktiebolag, every plan capability, a paying subscription",
    id="a1a1a1a1-0000-4000-8000-000000000001",
    companies=_company("aktiebolag"),
    company_settings=_settings("aktiebolag"),
    grants=_all_paid(),
    disabled_config_keys=[],
    subscription={"status": "active"},
    nav_flags=_no_nav(),
    has_expense_claims=False,
    has_pos_connection=False,
  ),
  RepresentativeCompany(
    name="enskild firma without salaries, trial expired (no plan capability)",
    id="a1a1a1a1-0000-4000-8000-000000000002",
    companies=_company("enskild_firma"),
    company_settings=_settings("enskild_firma", pays_salaries=False, mileage_enabled=True),
    grants=[_grant(key, "trial", LONG_AGO) for key in PAID_CAPABILITIES if key != "collections"],
    disabled_config_keys=[],
    subscription=None,
    nav_flags=_no_nav(),
    has_expense_claims=True,
    has_pos_connection=False,
  ),
  RepresentativeCompany(
    name="aktiebolag missing ai and bank_sync, bank_sync also turned off, every opt-in surface on",
    id="a1a1a1a1-0000-4000-8000-000000000003",
    companies=_company("aktiebolag"),
    company_settings=_settings("aktiebolag", dimensions_enabled=True, sales_orders_enabled=True, quotes_enabled=False, mileage_enabled=True),
    grants=[_grant("skatteverket", "manual", FAR_FUTURE), _grant("email_send", "manual", FAR_FUTURE)],
    disabled_config_keys=["bank_sync"],
    subscription=None,
    nav_flags={"has_webshop": True, "has_mileage_trips": True},
    has_expense_claims=True,
    has_pos_connection=True,
  ),
  RepresentativeCompany(
    name="enskild firma that pays salaries, every plan capability, ai turned off",
    id="a1a1a1a1-0000-4000-8000-000000000004",
    companies=_company("enskild_firma"),
    company_settings=_settings("enskild_firma", pays_salaries=True),
    grants=_all_paid(),
    disabled_config_keys=["ai"],
    subscription={"status": "active"},
    nav_flags=_no_nav(),
    has_expense_claims=False,
    has_pos_connection=False,
  ),
  RepresentativeCompany(
    name="archived ekonomisk förening, every plan capability",
    id="a1a1a1a1-0000-4000-8000-000000000005",
    companies=_company("ekonomisk_forening", "2026-09-01T00:00:00Z"),
    company_settings=_settings("ekonomisk_forening"),
    grants=_all_paid(),
    disabled_config_keys=[],
    subscription={"status": "active"},
    nav_flags=_no_nav(),
    has_expense_claims=False,
    has_pos_connection=False,
  ),
  RepresentativeCompany(
    name="ideell förening on an active trial",
    id="a1a1a1a1-0000-4000-8000-000000000006",
    companies=_company("ideell_forening"),
    company_settings=_settings("ideell_forening"),
    grants=[_grant(key, "trial", FAR_FUTURE) for key in PAID_CAPABILITIES if key != "collections"],
    disabled_config_keys=[],
    subscription=None,
    nav_flags=_no_nav(),
    has_expense_claims=False,
    has_pos_connection=False,
  ),
)


def representative_company_tables(c: RepresentativeCompany) -> dict[str, dict[str, Any]]:
  """What every reader of the menu, the tool list, the briefing and the v1 report may ask about one company, per
  table (the TS keyed them for createTableMockSupabase; `rpc:<name>` is that function's answer). Tables nobody asks
  about stay unset. A test on Postgres seeds these rows; the two rpc answers follow from capability_grants and from
  the webshop and mileage rows."""
  return {
    "companies": {"data": {"id": c.id, "name": "Representative", "org_number": None, **c.companies}},
    "company_settings": {"data": {"company_id": c.id, **c.company_settings}},
    "company_capability_config": {"data": [{"company_id": c.id, "capability_key": key, "enabled": False} for key in c.disabled_config_keys]},
    "company_subscriptions": {"data": c.subscription},
    "rpc:company_capability_grant_rows": {"data": c.grants},
    "rpc:get_dashboard_nav_flags": {"data": [c.nav_flags]},
    "expense_claims": {"data": [{"id": "claim-1"}] if c.has_expense_claims else []},
    "pos_connections": {"data": [{"id": "pos-1"}] if c.has_pos_connection else []},
    "company_members": {"data": {"company_id": c.id, "role": "owner", "companies": {"archived_at": c.companies["archived_at"], "name": "Representative"}}},
  }
