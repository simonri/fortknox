"""Port of src/lib/operations/__tests__/session-route-parity.test.ts: the ratchet for "everything you can do in the product is doable via
the API".

Every dashboard (session) write route must have an entry in SESSION_ROUTE_PARITY, every entry must still point at a real route, every `by`
must name a real public door, and the number of gaps must equal GAP_CEILING exactly. The routes are read from the app itself and from the
integrations' own route lists, so Accounted's case for parsing a route module's exports has the reading of the app in its place."""

import re

import pytest
from api.api_keys.scope_catalog import TOOL_SCOPE_MAP
from api.app import app
from api.integrations.loader import first_party_extensions
from api.operations.session_route_parity import GAP_CEILING, PAGE_ROUTES, SESSION_ROUTE_PARITY
from fastapi.routing import APIRoute, iter_route_contexts

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
EXT_PREFIX = "/api/extensions/ext/"
LIST_ENDPOINTS = "src/lib/api/v1/registry.ts:listEndpoints"
WAITING_ROUTES = "the dashboard routes of agent, mcp and onboarding"

# Accounted's routes whose module has not ported them yet: delete a line when its route lands.
WAITING = {
  *("POST /api/questions/:id/answer", "POST /api/questions/:id/close", "POST /api/questions/:id/reopen"),
  *("POST /api/grants/:id/revoke", "POST /api/grants/pause", "POST /api/grants/review", "PATCH /api/pending-operations/:id/items"),
  *("POST /api/settings/oauth-clients", "DELETE /api/settings/oauth-clients/:id", "POST /api/connector/sync"),
  *("PATCH /api/onboarding/state", "POST /api/onboarding/books/exit", "POST /api/sandbox/seed"),
}


def route_key(method: str, path: str) -> str:
  """A FastAPI path as a manifest key: {id} is :id, {p:path} is :p*."""
  return f"{method} /api" + re.sub(r"\{([^}:]+)(:path)?\}", lambda match: f":{match[1]}{'*' if match[2] else ''}", path)


def unnamed(key: str) -> str:
  """The key with its parameters unnamed: Fortknox may call one otherwise than Accounted."""
  return re.sub(r":\w+", ":_", key)


def app_route_keys() -> list[str]:
  """The app's own write routes, without v1 and the dispatcher of the integrations' routes."""
  return [
    route_key(method, route.path)
    for route in iter_route_contexts(app.routes)
    if isinstance(route.original_route, APIRoute) and not route.path.startswith(("/v1/", "/api/v1/", "/extensions/ext/"))
    for method in sorted(WRITE_METHODS & set(route.methods or ()))
  ]


def extension_route_keys() -> list[str]:
  """The integrations' routes as the dispatcher serves them, for the integrations this build loads."""
  return [
    f"{route.method} {EXT_PREFIX}{extension.id}{route.path}"
    for extension in first_party_extensions()
    for route in extension.api_routes or []
    if route.method in WRITE_METHODS
  ]


def extension_id_of(key: str) -> str | None:
  route_path = key.split(" ", 1)[1]
  return route_path.removeprefix(EXT_PREFIX).split("/")[0] if route_path.startswith(EXT_PREFIX) else None


LIVE = {unnamed(key): key for key in (*app_route_keys(), *extension_route_keys())}
LISTED = {unnamed(key) for key in SESSION_ROUTE_PARITY}


def stale_entries() -> set[str]:
  # An integration this build does not load (the core-only run) cannot prove its routes stale.
  loaded = {extension.id for extension in first_party_extensions()}
  return {key for key in SESSION_ROUTE_PARITY if unnamed(key) not in LIVE and ((extension := extension_id_of(key)) is None or extension in loaded)}


class TestSessionRouteParityManifest:
  def test_finds_the_apps_write_routes(self) -> None:
    keys = app_route_keys()
    assert len(keys) > 100
    assert "POST /api/supplier-invoices/:id/approve" in [re.sub(r":\w+", ":id", key) for key in keys]

  def test_reads_a_path_as_a_manifest_key(self) -> None:
    assert route_key("POST", "/log") == "POST /api/log"
    assert route_key("PATCH", "/dimensions/{id}/values/{value_id}") == "PATCH /api/dimensions/:id/values/:value_id"
    assert route_key("PUT", "/storage/{key:path}") == "PUT /api/storage/:key*"
    assert unnamed("PUT /api/storage/:key*") == unnamed("PUT /api/storage/:path*") != unnamed("PUT /api/storage/:path")

  def test_has_an_api_decision_for_every_dashboard_write_route(self) -> None:
    decided = LISTED | {unnamed(key) for key in PAGE_ROUTES}
    assert sorted(key for path, key in LIVE.items() if path not in decided) == [], (
      "New dashboard write with no API decision: add it to SESSION_ROUTE_PARITY (api.operations.session_route_parity) as covered, gap, "
      + "ui-only or machine, or to PAGE_ROUTES when it is a page's read or server action in Accounted."
    )

  def test_has_no_stale_entries(self) -> None:
    assert sorted(stale_entries() - WAITING) == [], "SESSION_ROUTE_PARITY entries with no route behind them: delete them."

  @pytest.mark.needs_stub(WAITING_ROUTES)
  def test_every_route_of_accounteds_is_there(self) -> None:
    assert stale_entries() == set()

  def test_a_page_route_is_live_reasoned_and_decided_once(self) -> None:
    assert sorted(key for key in PAGE_ROUTES if unnamed(key) not in LIVE) == []
    assert LISTED & {unnamed(key) for key in PAGE_ROUTES} == set()
    assert [key for key, reason in PAGE_ROUTES.items() if not reason.strip()] == []

  def test_points_every_covered_entry_at_a_real_tool_or_names_a_v1_endpoint(self) -> None:
    covered = {key: entry["by"] for key, entry in SESSION_ROUTE_PARITY.items() if entry["status"] == "covered"}
    assert [key for key, doors in covered.items() if not doors] == [], "covered entries need at least one `by` door"
    v1 = re.compile(r"(GET|POST|PUT|PATCH|DELETE) /api/v1/\S+")
    unknown = [f"{key} -> {door}" for key, doors in covered.items() for door in doors if door not in TOOL_SCOPE_MAP and not v1.fullmatch(door)]
    assert unknown == [], "`by` must name a registered v1 endpoint or a TOOL_SCOPE_MAP tool"

  @pytest.mark.needs_stub(LIST_ENDPOINTS)
  def test_points_every_covered_entry_at_a_registered_v1_endpoint(self) -> None:
    """Part of the case above: the v1 endpoint registry is public_api's."""
    from api.public_v1.service import list_endpoints  # type: ignore[attr-defined]

    registered = {f"{endpoint.method} {endpoint.path}" for endpoint in list_endpoints()}
    doors = {door for entry in SESSION_ROUTE_PARITY.values() if entry["status"] == "covered" for door in entry["by"] if " " in door}
    assert sorted(doors - registered) == []

  def test_gives_the_dashboard_approve_and_reject_routes_a_v1_door_beside_the_mcp_tool(self) -> None:
    """An attest flow built outside Fortknox decides staged writes over REST as it does over MCP. That both v1 doors are registered is
    the case above's."""
    base = "/api/v1/companies/:companyId/pending-operations/:id"
    for path, verb in ((":id/commit", "approve"), ("bulk-commit", "approve"), (":id/reject", "reject"), ("bulk-reject", "reject")):
      entry = SESSION_ROUTE_PARITY[f"POST /api/pending-operations/{path}"]
      assert entry["status"] == "covered", path
      assert {f"POST {base}/{verb}", f"gnubok_{verb}_pending_operation"} <= set(entry["by"]), path

  def test_gives_every_ui_only_and_machine_entry_a_reason(self) -> None:
    bare = [
      key for key, entry in SESSION_ROUTE_PARITY.items() if (entry["status"] == "ui-only" or entry["status"] == "machine") and not entry["reason"].strip()
    ]
    assert bare == []

  def test_keeps_the_gap_count_at_gap_ceiling_exactly(self) -> None:
    gaps = sum(entry["status"] == "gap" for entry in SESSION_ROUTE_PARITY.values())
    assert gaps == GAP_CEILING, (
      f"{gaps} gaps but GAP_CEILING is {GAP_CEILING}. Fewer: lower it. More: prefer adding the API door; if the gap is deliberate, raise it "
      + "in the same diff so review sees it."
    )
