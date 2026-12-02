"""The integration contract (port of src/lib/extensions/types.ts).

Accounted's former extensions are Fortknox modules (PLAN 4.8), but the contract they hand the core stays: an
`Extension` declares API routes (served by the /extensions/ext dispatcher), event handlers (wired to the event bus by
the registry), and named services the core looks up by name (payment links, the Skatteverket core actions). The
marketplace metadata (`ExtensionDefinition`, `Sector`) keeps the TS keys, since the settings UI reads it as JSON.

Differences from the TS, both forced by Python's runtime:
- A context carries the request's database `session` where the TS carried a Supabase client.
- A route handler is `handler(request, ctx)`: the dispatcher passes None for ctx where the TS passed nothing.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal, NotRequired, Protocol, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

from api.events.types import CoreEvent

if TYPE_CHECKING:
  from api.integrations.context_factory import ExtensionServices, ExtensionSettings, ExtensionStorage

# ============================================================
# Extension Marketplace Types
# ============================================================

type ExtensionCategory = Literal["accounting", "reports", "import", "operations"]
"""Extension category for marketplace grouping."""

type SectorSlug = Literal["general"]
"""Sector slugs for extension organization."""

type ExtensionDataPattern = Literal["core", "manual", "both"]
"""How an extension gets its data."""

type HttpMethod = Literal["GET", "POST", "PUT", "DELETE", "PATCH"]


class QuickActionDefinition(TypedDict):
  """Dashboard quick action declared by an extension."""

  label: str
  description: str
  icon: str
  href: NotRequired[str]
  event: NotRequired[str]
  order: NotRequired[int]


class ExtensionDefinition(TypedDict):
  """Extension metadata for the marketplace and workspace routing."""

  slug: str
  name: str
  sector: SectorSlug
  category: ExtensionCategory
  description: str
  longDescription: str
  icon: str
  entityTypes: NotRequired[list[str]]
  dataPattern: ExtensionDataPattern
  readsCoreTables: NotRequired[list[str]]
  hasOwnData: NotRequired[bool]
  quickAction: NotRequired[QuickActionDefinition]
  # Notice shown when enabling: e.g. external subscription requirement
  subscriptionNotice: NotRequired[str]


class Sector(TypedDict):
  """Sector definition with its extensions."""

  slug: SectorSlug
  name: str
  icon: str
  description: str
  extensions: list[ExtensionDefinition]


# ============================================================
# Extension Interface & Supporting Types
# ============================================================


@dataclass(frozen=True, slots=True)
class RouteDefinition:
  """A route exposed by an extension (page route)."""

  path: str
  label: str


type ApiRouteHandler = Callable[[Request, "ExtensionContext | None"], Awaitable[Response]]


@dataclass(frozen=True, slots=True)
class ApiRouteDefinition:
  """An API route exposed by an extension.

  Auth/context modes:
    - default: requires auth AND a resolved company; ctx is passed to the handler. Role gates are declared, not
      coded: the dispatcher answers 403 before the handler runs, with the same checks with_route_context makes. A
      write method (POST, PUT, PATCH, DELETE) refuses viewers by default, as if it declared `require_write`, unless
      the route sets `viewer_may`.
    - `skip_auth`: no auth, no ctx (e.g. OAuth callbacks)
    - `skip_company_context`: auth required, no ctx (pre-onboarding routes, e.g. TIC /lookup used while the user
      types their org number); handlers that opt in must tolerate a missing context.

  `require_write` refuses viewers (and callers without a membership). `require_admin` refuses everyone but owner and
  admin, by the database's own predicate (user_is_company_admin), and implies `require_write`. `viewer_may` opts a
  write-method route out of the default viewer refusal: only for a route that changes nothing (search, preview,
  compute, export, a dry run) or whose handler decides the viewer case itself; ignored with `require_write` or
  `require_admin`.
  """

  method: HttpMethod
  path: str
  handler: ApiRouteHandler
  skip_auth: bool = False
  skip_company_context: bool = False
  require_write: bool = False
  require_admin: bool = False
  viewer_may: bool = False


@dataclass(frozen=True, slots=True)
class SidebarItem:
  """Sidebar navigation item added by an extension."""

  label: str
  path: str
  icon: str | None = None
  order: int | None = None


@dataclass(frozen=True, slots=True)
class ReportDefinition:
  """Report type added by an extension."""

  id: str
  name: str
  description: str


@dataclass(frozen=True, slots=True)
class SettingsPanelDefinition:
  """Settings panel exposed by an extension."""

  label: str
  path: str


@dataclass(frozen=True, slots=True)
class TaxCodeDefinition:
  """Tax code definition added by an extension."""

  code: str
  rate: Decimal
  description: str


@dataclass(frozen=True, slots=True)
class DimensionDefinition:
  """Dimension type definition added by an extension."""

  id: str
  name: str
  description: str


@dataclass(frozen=True, slots=True)
class MappingRuleTypeDefinition:
  """Mapping rule type added by an extension."""

  id: str
  name: str
  description: str


type ExtensionEventCallback = Callable[[Any, "ExtensionContext | None"], Awaitable[None] | None]


@dataclass(frozen=True, slots=True)
class ExtensionEventHandler:
  """Event handler registration for an extension: `handler(payload, ctx)`."""

  event_type: str
  handler: ExtensionEventCallback


class ExtensionLogger(Protocol):
  """Logger interface for extensions."""

  def info(self, message: str, *args: Any) -> None: ...

  def warn(self, message: str, *args: Any) -> None: ...

  def error(self, message: str, *args: Any) -> None: ...


@dataclass(frozen=True, slots=True)
class ExtensionContext:
  """Context passed to extension route handlers, lifecycle hooks and event handlers."""

  user_id: str
  company_id: str
  extension_id: str
  session: AsyncSession
  emit: Callable[[CoreEvent], Awaitable[None]]
  settings: "ExtensionSettings"
  storage: "ExtensionStorage"
  log: ExtensionLogger
  services: "ExtensionServices"
  # Stable id for the inbound HTTP request (`req_<uuid>`), in the response envelope and the X-Request-Id header so
  # support staff can grep the logs by it.
  request_id: str | None = None


type ExtensionService = Callable[..., Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class Extension:
  """The contract for all add-ons: they declare what they provide and the registry wires it into the system."""

  id: str
  name: str
  version: str
  sector: SectorSlug | None = None

  # Surfaces
  routes: list[RouteDefinition] | None = None
  api_routes: list[ApiRouteDefinition] | None = None
  sidebar_items: list[SidebarItem] | None = None
  event_handlers: list[ExtensionEventHandler] | None = None
  mapping_rule_types: list[MappingRuleTypeDefinition] | None = None
  report_types: list[ReportDefinition] | None = None
  settings_panel: SettingsPanelDefinition | None = None
  tax_codes: list[TaxCodeDefinition] | None = None
  dimension_types: list[DimensionDefinition] | None = None

  # Named services this extension provides to core via registry lookup
  services: dict[str, ExtensionService] | None = None

  # Lifecycle hooks
  on_install: Callable[[ExtensionContext], Awaitable[None]] | None = None
  on_uninstall: Callable[[ExtensionContext], Awaitable[None]] | None = None
