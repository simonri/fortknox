"""Port of src/lib/permissions/__tests__/preset-equivalence.test.ts at the f55bc8614 pin (3 cases, 3 ported; 3
needs_stub).

Preset equivalence: the role presets reproduce today's gates. For every dashboard write route the door catalog gives a
permission, and for every role, "the role's preset holds the permission" equals "today's gate lets the role through",
except for the routes listed in api.companies.member_permissions.preset_exceptions, each with the reason the preset
cannot (or should not) say the same.

Today's gate is read from the route itself: with_route_context's require_admin / require_write / neither, an
integration route's declared require_admin / require_write at the dispatcher (a write method without viewer_may counts
as require_write), the invoicer allowlist (INVOICER_ROUTES), and HAND_ROLLED_GATES for routes that check a role in their
handler. A route whose gate cannot be read and is not in HAND_ROLLED_GATES fails the test, so a new route gets a
decision.

The exception lists are exact: a route that stops disagreeing fails as stale, so the list only shrinks when today's
gates and the presets meet.

Where the TS read each Next.js route file's source for its withRouteContext options, this reads the Fortknox endpoint
that serves the route (Accounted's path minus `/api`, `:param` as `{param}`) and the `@with_route_context(...)`
decorator in its source. All three cases walk the dashboard route parity table (agent) and the invoicer route list
(auth.api.04), so they wait for those owners (needs_stub, stubs/tenancy.csv); the walk is imported inside the bodies.
"""

import inspect
import re
from collections.abc import Callable
from typing import Any, Literal

import pytest
from api.common.shared_types import CompanyRole
from api.companies.member_permissions.doors import DoorClass, session_route_door
from api.companies.member_permissions.preset_exceptions import PRESET_EXCEPTIONS
from api.companies.member_permissions.presets import preset_has

SESSION_ROUTE_PARITY = "src/lib/operations/session-route-parity.ts:SESSION_ROUTE_PARITY"
INVOICER_ROUTES = "src/lib/auth/invoicer-role.ts:INVOICER_ROUTES"

ROLES: list[CompanyRole] = ["owner", "admin", "member", "viewer", "invoicer"]
EXT_PREFIX = "/api/extensions/ext/"

# A route's gate today:
#   none    with_route_context with no role option: every role (the invoicer by its allowlist)
#   write   require_write: every role but the viewer (the invoicer by its allowlist)
#   admin   require_admin: owner and admin
#   owner   the owner only
#   reader  every role but the invoicer, whatever its allowlist
#   all     every role, the invoicer included
type Gate = Literal["none", "write", "admin", "owner", "reader", "all"]

# Routes whose handler checks a role itself, or whose wrapper the reader cannot read.
HAND_ROLLED_GATES: dict[str, Gate] = {
  # The assistant: require_auth and a membership; the handler refuses only the invoicer.
  "POST /api/agent/ask": "reader",
  "POST /api/agent/invoke": "reader",
  # The handler refuses everyone but the owner.
  "POST /api/company/:id/delete": "owner",
  # Bank payment packs charge the company's card: the handler refuses everyone but the owner.
  "POST /api/billing/payment-packs": "owner",
  # require_write at the route; reset_company_for_migration refuses everyone but the owner.
  "POST /api/company/:id/migration-reset": "owner",
  # require_write at the route; loadMemberForManagement asks for the owner, as enforce_company_member_role_transitions
  # does.
  "PATCH /api/company/members/:id": "owner",
  # require_write at the route; the handler (or loadMemberForManagement, loadInviteForManagement) asks for owner or
  # admin.
  "DELETE /api/company/members/:id": "admin",
  "POST /api/company/members/invite": "admin",
  "POST /api/company/members/invite/:id": "admin",
  "PATCH /api/company/members/invite/:id": "admin",
  "DELETE /api/company/members/invite/:id": "admin",
  # require_write at the route; minting a key asks for owner or admin in the handler.
  "POST /api/settings/api-keys": "admin",
  # require_write at the route; invoice_payee_defaults' RLS write policy is user_is_company_admin.
  "PUT /api/cash-accounts/payee-defaults": "admin",
  # The consent page: any member connects, the scopes capped by role (capScopesForRole).
  "POST /api/mcp-oauth/authorize": "all",
  # registerParseRoute wraps with_route_context with no role option.
  "POST /api/import/customers/parse": "none",
  "POST /api/import/suppliers/parse": "none",
  "POST /api/import/articles/parse": "none",
  # Integration handlers that check the role the dispatcher does not.
  "POST /api/extensions/ext/email/sending-domain": "admin",
  "PATCH /api/extensions/ext/email/sending-domain": "admin",
  "DELETE /api/extensions/ext/email/sending-domain": "admin",
  "POST /api/extensions/ext/email/sending-domain/verify": "admin",
  "POST /api/extensions/ext/invoice-inbox/inbox/rotate": "admin",
  "POST /api/extensions/ext/invoice-inbox/inbox/previous/stop": "admin",
  "POST /api/extensions/ext/mail/oauth/start": "write",
  "POST /api/extensions/ext/arcim-migration/invoice-completion/retry": "write",
  # Acting at Skatteverket: requireSkvWriteRole refuses viewer and invoicer (the skatteverket integration's
  # write-role-gate test derives the set).
  "POST /api/extensions/ext/skatteverket/declaration/draft": "write",
  "DELETE /api/extensions/ext/skatteverket/declaration/draft": "write",
  "PUT /api/extensions/ext/skatteverket/declaration/lock": "write",
  "DELETE /api/extensions/ext/skatteverket/declaration/lock": "write",
  "POST /api/extensions/ext/skatteverket/declaration/submit": "write",
  "POST /api/extensions/ext/skatteverket/agi/submit": "write",
  "POST /api/extensions/ext/skatteverket/agi/send-for-signing": "write",
  "POST /api/extensions/ext/skatteverket/agi/granskningsunderlag": "write",
  "POST /api/extensions/ext/skatteverket/agi/lasUpp": "write",
  "DELETE /api/extensions/ext/skatteverket/system-connection": "write",
  "POST /api/extensions/ext/skatteverket/system-connection/deeplink": "write",
  "POST /api/extensions/ext/skatteverket/system-connection/verify": "write",
}

# -- Reading today's gate ----------------------------------------------------------------------------------------------


def route_handlers() -> dict[str, Callable[..., Any]]:
  """The Fortknox endpoints by their Accounted route key ('POST /api/invoices/:id/convert'), v1 left out as the TS
  left out app/api/v1."""
  from api.app import app
  from fastapi.routing import APIRoute, iter_route_contexts

  out: dict[str, Callable[..., Any]] = {}
  for route in iter_route_contexts(app.routes):
    if not isinstance(route.original_route, APIRoute) or route.path.startswith(("/api/v1/", "/v1/")):
      continue
    pattern = re.sub(r"\{([^}:]+)(?::path)?\}", lambda m: f":{m.group(1)}", route.path)
    for method in route.methods:
      out[f"{method} /api{pattern}"] = route.endpoint
  return out


def handler_gate(handler: Callable[..., Any]) -> Gate | None:
  """The gate of one endpoint, or None when it is not a with_route_context endpoint."""
  try:
    source = inspect.getsource(inspect.unwrap(handler))
  except (OSError, TypeError):
    return None
  # Comments out: a comment may name the option it explains not taking.
  source = re.sub(r"^\s*#.*$", "", source, flags=re.M)
  decorator = re.search(r"@with_route_context\(([^)]*)\)", source)
  if decorator is None:
    return None
  if re.search(r"require_admin\s*=\s*True", decorator.group(1)):
    return "admin"
  if re.search(r"require_write\s*=\s*True", decorator.group(1)):
    return "write"
  return "none"


def extension_routes() -> tuple[dict[str, tuple[bool, bool]], set[str]]:
  from api.integrations.loader import first_party_extensions

  routes: dict[str, tuple[bool, bool]] = {}
  extensions = first_party_extensions()
  for extension in extensions:
    for route in extension.api_routes or []:
      # The dispatcher refuses viewers on a company-context write method unless the route declares viewer_may, as if
      # it declared require_write.
      viewer_refused_by_default = (
        route.method != "GET" and not route.skip_auth and not route.skip_company_context and getattr(route, "viewer_may", False) is not True
      )
      routes[f"{route.method} {EXT_PREFIX}{extension.id}{route.path}"] = (
        getattr(route, "require_admin", False) is True,
        getattr(route, "require_write", False) is True or viewer_refused_by_default,
      )
  return routes, {e.id for e in extensions}


def extension_id_of(key: str) -> str | None:
  route_path = key[key.find(" ") + 1 :]
  return route_path[len(EXT_PREFIX) :].split("/")[0] if route_path.startswith(EXT_PREFIX) else None


class GateReader:
  def __init__(self) -> None:
    self.handlers = route_handlers()
    self.extension_routes, self.loaded_extension_ids = extension_routes()

  def today_gate(self, key: str) -> Gate | None | Literal[False]:
    """Today's gate of a route, None when it cannot be read, False when this build does not load its integration (the
    TS's undefined)."""
    extension_id = extension_id_of(key)
    if extension_id and extension_id not in self.loaded_extension_ids:
      return False
    if key in HAND_ROLLED_GATES:
      return HAND_ROLLED_GATES[key]
    if extension_id:
      route = self.extension_routes.get(key)
      if route is None:
        return None
      require_admin, require_write = route
      return "admin" if require_admin else "write" if require_write else "none"
    handler = self.handlers.get(key)
    return handler_gate(handler) if handler is not None else None


def invoicer_allowlisted(key: str) -> bool:
  """Is the route on the invoicer allowlist? Its keys write every path parameter as [id]."""
  from api.auth.invoicer_role import INVOICER_ROUTES  # type: ignore[attr-defined]

  return re.sub(r":[A-Za-z_]+", "[id]", key) in INVOICER_ROUTES


def today_allows(gate: Gate, role: CompanyRole, key: str) -> bool:
  """Does today's gate let the role through? The invoicer by the allowlist on every route, integration routes
  included: the dispatcher applies it too since W0, so the allowlist is the rule compared."""
  if role == "invoicer":
    if gate == "all":
      return True
    if gate in ("none", "write"):
      return invoicer_allowlisted(key)
    return False
  match gate:
    case "none" | "reader" | "all":
      return True
    case "write":
      return role != "viewer"
    case "admin":
      return role in ("owner", "admin")
    case "owner":
      return role == "owner"


def preset_allows(door: DoorClass, role: CompanyRole) -> bool:
  return preset_has(role, door.permission) or (door.or_permission is not None and preset_has(role, door.or_permission))


def permission_routes() -> list[tuple[str, DoorClass]]:
  from api.agent.service import SESSION_ROUTE_PARITY as parity  # type: ignore[attr-defined]

  out: list[tuple[str, DoorClass]] = []
  for key, entry in parity.items():
    if entry["status"] == "machine":
      continue
    door = session_route_door(key)
    if isinstance(door, DoorClass):
      out.append((key, door))
  return out


class TestPresetEquivalenceWithTheRouteGatesOfToday:
  @pytest.mark.needs_stub(SESSION_ROUTE_PARITY)
  def test_reads_a_gate_for_every_route_the_door_catalog_gives_a_permission(self) -> None:
    reader = GateReader()
    unread = [key for key, _ in permission_routes() if reader.today_gate(key) is None]
    assert unread == [], "A route whose role check the test cannot read: add its gate to HAND_ROLLED_GATES with the reason."

  @pytest.mark.needs_stub(SESSION_ROUTE_PARITY)
  def test_names_only_live_routes_in_hand_rolled_gates(self) -> None:
    _, loaded = extension_routes()
    live = {key for key, _ in permission_routes()}
    stale = [key for key in HAND_ROLLED_GATES if key not in live and ((ext := extension_id_of(key)) is None or ext in loaded)]
    assert stale == []

  @pytest.mark.needs_stub(SESSION_ROUTE_PARITY)
  @pytest.mark.needs_stub(INVOICER_ROUTES)
  def test_agrees_with_every_gate_for_every_role_but_for_the_listed_exceptions(self) -> None:
    reader = GateReader()
    expected: dict[str, set[str]] = {}
    for exception in PRESET_EXCEPTIONS:
      for key in exception.routes:
        extension_id = extension_id_of(key)
        if extension_id and extension_id not in reader.loaded_extension_ids:
          continue
        expected.setdefault(key, set()).update(exception.roles)
    actual: dict[str, set[str]] = {}
    for key, door in permission_routes():
      gate = reader.today_gate(key)
      if not gate:
        continue
      for role in ROLES:
        if preset_allows(door, role) == today_allows(gate, role, key):
          continue
        actual.setdefault(key, set()).add(role)

    def show(groups: dict[str, set[str]]) -> list[str]:
      return sorted(f"{key} [{', '.join(sorted(roles))}]" for key, roles in groups.items())

    assert show(actual) == show(expected), "the preset and the gate of today disagree: fix the door, or list the route as an exception with its reason"
