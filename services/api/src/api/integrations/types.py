"""The integration contract (port of src/lib/extensions/types.ts).

Accounted's former extensions are Fortknox modules (PLAN 4.8), but the contract they hand the core stays: an
`Extension` declares API routes (served by the /extensions/ext dispatcher), event handlers (wired to the event bus by
the registry), and named services the core looks up by name (payment links, the Skatteverket core actions). The
marketplace metadata (`ExtensionDefinition`) keeps the TS keys, since the settings UI reads it as JSON.

Differences from the TS, both forced by Python's runtime:
- A context carries the request's database `session` where the TS carried a Supabase client.
- A route handler is `handler(request, ctx)`: the dispatcher passes None for ctx where the TS passed nothing.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, NotRequired, Protocol, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

from api.events.types import CoreEvent

if TYPE_CHECKING:
  from api.integrations.context_factory import ExtensionServices, ExtensionSettings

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


# ============================================================
# Extension Interface & Supporting Types
# ============================================================


type ApiRouteHandler = Callable[[Request, "ExtensionContext | None"], Awaitable[Response]]


@dataclass(frozen=True, slots=True)
class ApiRouteDefinition:
  """An API route exposed by an extension: exactly one of three modes (the TS union ContextApiRoute | PublicApiRoute |
  NoCompanyApiRoute, which the type checker enforced; here construction refuses a mix).

    - default (ContextApiRoute): the dispatcher has authenticated the caller and resolved their active company before
      the handler runs, so ctx is always there. Role gates are declared, not coded: the dispatcher answers 403 before
      the handler runs, with the same checks with_route_context makes. A write method (POST, PUT, PATCH, DELETE)
      refuses viewers by default, as if it declared `require_write`, unless the route sets `viewer_may`.
    - `skip_auth` (PublicApiRoute): no auth and no ctx (e.g. OAuth callbacks from external providers).
    - `skip_company_context` (NoCompanyApiRoute): auth required but NOT a resolved company context: routes that run
      during onboarding, before the user has a company (e.g. TIC /lookup while the user types their org number). No
      ctx.

  `require_write` refuses viewers (and callers without a membership). `require_admin` refuses everyone but owner and
  admin, by the database's own predicate (user_is_company_admin), and implies `require_write`. `viewer_may` opts a
  write-method route out of the default viewer refusal: only for a route that changes nothing (search, preview,
  compute, export, a dry run), or one whose handler decides the viewer case itself; give the reason in a comment at
  the route. Ignored with `require_write` or `require_admin`. The three are context-route fields only.
  """

  method: HttpMethod
  path: str
  handler: ApiRouteHandler
  skip_auth: bool = False
  skip_company_context: bool = False
  require_write: bool = False
  require_admin: bool = False
  viewer_may: bool = False

  def __post_init__(self) -> None:
    if self.skip_auth and self.skip_company_context:
      raise ValueError("An extension API route is public (skip_auth) or company-less (skip_company_context), not both")
    if (self.skip_auth or self.skip_company_context) and (self.require_write or self.require_admin or self.viewer_may):
      raise ValueError("require_write, require_admin and viewer_may apply to company-context routes only")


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
  """Context passed to extension API route and event handlers. In a route the session is the request's; in an event
  handler it is the emitter's (api.integrations.registry), so every query filters by `company_id`."""

  user_id: str
  company_id: str
  extension_id: str
  session: AsyncSession
  emit: Callable[[CoreEvent], Awaitable[None]]
  settings: "ExtensionSettings"
  log: ExtensionLogger
  services: "ExtensionServices"
  # Stable id for the inbound HTTP request (`req_<uuid>`), in the response envelope and the X-Request-Id header so
  # support staff can grep the logs by it.
  request_id: str | None = None
  # True when the caller signed in anonymously (a sandbox demo session). Set by the route dispatcher from the
  # authenticated user, so a route never asks auth again; None outside an HTTP request.
  is_anonymous: bool | None = None


type ExtensionService = Callable[..., Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class Extension:
  """The contract for all add-ons: they declare what they provide (API routes, event handlers, services) and the
  registry wires it into the system."""

  id: str
  name: str
  version: str
  sector: SectorSlug | None = None

  # Surfaces
  api_routes: list[ApiRouteDefinition] | None = None
  event_handlers: list[ExtensionEventHandler] | None = None

  # Named services this extension provides to core via registry lookup
  services: dict[str, ExtensionService] | None = None
