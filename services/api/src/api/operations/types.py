"""What an operation is (port of src/lib/operations/types.ts).

An operation is one thing a user can do to their books (create an account, register a supplier invoice), defined once and served
through every machine door:

- v1 REST, which also documents it in the OpenAPI spec;
- MCP: an operation with an `mcp` binding is a tool (a read runs, a write stages a pending operation that a human approves);
- the approval of a pending operation of `mcp.stage.pending_type`, which runs the same `run`.

The dashboard's routes call the service functions the operation wraps, so the UI and the API cannot drift apart. Every door
establishes that the caller is a non-viewer member of the company, and nothing more: an operation whose writes the dashboard reserves
for owners and admins calls api.operations.access.require_company_admin in its service, on a dry run too.

The scope catalogue, the risk tiers and the approval vocabulary stay tables of their own.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, NotRequired, Protocol, TypedDict
from uuid import UUID

from api.accounts.ops import LedgerOperationContext
from api.agent.risk_tiers import PendingOperationType
from api.api_keys.scope_catalog import ApiKeyScope
from api.common.zod import ZodModel
from api.invoices.service import OperationOutcome as OperationOutcome

type OperationHttpMethod = Literal["GET", "POST", "PATCH", "PUT", "DELETE"]
type OperationRisk = Literal["low", "medium", "high"]
type Fields = dict[str, Any]


class NoInput(ZodModel):
  """The input of an operation that takes none (z.object({}))."""


@dataclass(frozen=True, slots=True, kw_only=True)
class OperationContext(LedgerOperationContext):
  """Who is acting and for which company. Every door builds one."""

  user_id: UUID
  pending_operation_id: UUID | None = None
  """Set by the approval path only: this run is the approval of that pending operation."""
  door: Literal["mcp"] | None = None
  """Set by the MCP door of a direct write (OperationMcpBinding.direct), for an operation that records who wrote a row."""
  api_key_id: str | None = None
  """The key a v1 request came with, for an operation that charges the per-key budget the MCP door charges."""


class OperationWarning(TypedDict):
  """A non-blocking note about a write that went through."""

  code: str
  message_sv: str
  message_en: str


class OperationExample(TypedDict):
  request: NotRequired[Fields]
  response: Fields


@dataclass(frozen=True, slots=True, kw_only=True)
class OperationDocs:
  summary: str
  """One sentence; the first line of the OpenAPI description."""
  description: str
  """Also the MCP tool's description when `mcp.description` is absent."""
  use_when: str
  do_not_use_for: str
  """What looks similar but is not this."""
  pitfalls: Sequence[str]
  example: OperationExample


@dataclass(frozen=True, slots=True, kw_only=True)
class OperationHttpBinding:
  method: OperationHttpMethod
  path: str
  """The v1 path pattern, e.g. '/api/v1/companies/:companyId/dimensions/:id'."""
  path_params: Mapping[str, str] = field(default_factory=dict)
  """Path segment to input field, e.g. {'id': 'dimension_id'}: merged into the input before validation, so the input names the id as
  the MCP tool, which has no path, must."""
  require_idempotency_key: bool | None = None
  """Writes require an Idempotency-Key header. None: true for a write."""


class OperationStageExtras(TypedDict, total=False):
  next: Fields
  """The obvious follow-up call: {description, tool?, args?}."""
  periodDate: str
  """The date whose period status the staging answer reports."""
  complianceNote: str
  """An advisory warning the approver sees."""


class StageTitle(Protocol):
  def __call__(self, input_: Fields, preview: Fields | None = None, /) -> str: ...


def fixed_title(title: str) -> StageTitle:
  """The title of a staged call that reads the same whatever it changes."""
  return lambda _input, _preview=None: title


@dataclass(frozen=True, slots=True, kw_only=True)
class OperationStage:
  """How a write stages. The functions are pure: no I/O."""

  pending_type: PendingOperationType
  title: StageTitle
  """The one line the approver sees, in Swedish. `preview` is the dry run's, for a title that names what the input points at."""
  upgrade_params: Callable[[Fields], Fields] | None = None
  """Rewrites params staged in an older shape into the input, before validation. Delete one 30 days after its switch reached
  production, once no older pending row of the type is left."""
  pin_params: Callable[[Fields, Fields], Fields] | None = None
  """(input, preview) -> the params to stage, when the commit must hold to what the approver saw. Itself a valid input."""
  extras: Callable[[Fields, Fields], OperationStageExtras] | None = None
  preview: Callable[[Fields, Fields], Fields] | None = None
  """The preview the approver and the agent see, when the dry run's does not read well on the approval card."""
  refusal: Callable[[Fields, Fields, Sequence[ApiKeyScope] | None], Exception | None] | None = None
  """({code, details?}, input, the key's scopes) -> the error a refused staging reaches the agent as, when the registry sentence is not
  enough to act on. It never points at a tool the key cannot call. None keeps the registry sentence."""


@dataclass(frozen=True, slots=True, kw_only=True)
class OperationMcpBinding:
  name: str
  """gnubok_*; the accounted_* alias is derived."""
  title: str
  description: str | None = None
  """At most 280 characters for a staged write, which says "Stage": nothing reaches the books until a human approves."""
  visibility: Literal["default", "search"] = "search"
  """'search' keeps the tool out of tools/list, whose size is budgeted; it is found through gnubok_search_tools."""
  keywords: Sequence[str] = ()
  """Lowercase matcher synonyms. Never serialized."""
  destructive_hint: bool = False
  idempotent_hint: bool = False
  direct: bool = False
  """A write that is not bookkeeping and commits on the call, for a scope in DIRECT_WRITE_SCOPES only. Exclusive with `stage`."""
  stage: OperationStage | None = None


class OperationRun(Protocol):
  def __call__(self, ctx: OperationContext, input_: Fields, /, *, dry_run: bool) -> Awaitable[OperationOutcome]: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class Operation:
  """defineOperation. `run` takes the parsed input (api.common.zod.zod_output: a key the caller left out is absent)."""

  id: str
  """'<resource>.<verb>', e.g. 'dimensions.create'."""
  kind: Literal["read", "write"]
  scope: ApiKeyScope
  risk: OperationRisk
  reversible: bool
  """A single later call can undo it."""
  docs: OperationDocs
  input: type[ZodModel]
  output: Any
  """The success payload's schema, the `data` of the v1 envelope."""
  error_codes: Sequence[str] = ()
  stage_on_error_codes: Sequence[str] = ()
  """A direct v1 write with one of these refusals is staged through its MCP binding instead."""
  http: OperationHttpBinding | None = None
  mcp: OperationMcpBinding | None = None
  volatile_preview_keys: Sequence[str] = ()
  """Top-level preview keys the preview token leaves out: recomputed on every call, and by the commit. Never a value that moves with
  the calendar or with other writers."""
  run: OperationRun
