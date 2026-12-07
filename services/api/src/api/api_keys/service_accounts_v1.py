"""What the v1 service-account routes share (port of src/lib/service-accounts/v1.ts): the request and response
schemas the registry publishes, the caller built from the route context, and the one gate and failure mapping every
route runs.

Routes (public_api.api.14): /api/v1/companies/{companyId}/service-accounts (GET list, POST create), /{id} (GET),
/{id}/revoke (POST), /{id}/keys (POST mint) and /{id}/keys/{keyId}/revoke (POST). All need the scope
service_accounts:manage, a person's key, and an owner or admin.
"""

from typing import Annotated, Any, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.api_keys.scope_catalog import ALL_SCOPES
from api.api_keys.service import ApiKeyServiceAccount
from api.api_keys.service_accounts import (
  SERVICE_ACCOUNTS_MANAGE_SCOPE,
  CallerActor,
  ServiceAccountCaller,
  ServiceAccountFailure,
  assert_can_manage_service_accounts,
)
from api.common.logger import Logger
from api.common.zod import ZBool, ZodModel, ZString, compile_js_regex, js_trim, max_len, min_len, refine, uuid
from api.public_v1.service import v1_error_response_from_code

_UUID_RE = compile_js_regex(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", ignore_case=True)


def is_uuid(value: str) -> bool:
  """True for a well-formed id. A malformed path id is answered like an id that is not the company's (404), without a
  query that would fail on the cast."""
  return bool(_UUID_RE.match(value))


class ServiceAccountSchema(BaseModel):
  id: UUID
  company_id: UUID
  name: str = Field(description="Shown as the actor of every write the account makes (behandlingshistorik, the voucher).")
  sponsor_user_id: UUID = Field(
    description="The person who answers for the account: an owner or admin of the company. Its keys act as this user for access, and every row they write carries this user."  # noqa: E501
  )
  status: Literal["active", "suspended", "revoked"] = Field(
    description="active: its keys work. suspended: the sponsor is no longer an owner or admin (or the company is archived), so its keys answer 403 SERVICE_ACCOUNT_SUSPENDED until that changes. revoked: final, its keys are revoked."  # noqa: E501
  )
  created_by: UUID
  created_at: str
  revoked_at: str | None
  revoked_by: UUID | None


class ServiceAccountKeySchema(BaseModel):
  id: UUID
  name: str
  key_prefix: str = Field(description="The first characters of the key, for recognising it. The key itself is shown once, when minted.")
  scopes: list[str]
  mode: Literal["live", "test"]
  access: Literal["read_write", "read_only"] = Field(description="read_only: only read scopes apply in the company, whatever scopes the key holds.")
  created_at: str
  last_used_at: str | None
  revoked_at: str | None


class ServiceAccountDetailSchema(ServiceAccountSchema):
  keys: list[ServiceAccountKeySchema] = Field(description="Every key of the account, live and revoked, newest first. Never the secrets.")


class MintedServiceAccountKeySchema(ServiceAccountKeySchema):
  service_account_id: UUID
  key: str = Field(description="The secret (gnubok_sk_...), returned exactly once: store it now. Only its SHA-256 is kept.")


type _Name = Annotated[ZString, min_len(1), max_len(100), refine(lambda value: len(js_trim(value)) > 0, "name must not be blank")]
type _Uuid = Annotated[ZString, uuid()]

GRANTABLE_SCOPES: list[str] = [scope for scope in ALL_SCOPES if scope != SERVICE_ACCOUNTS_MANAGE_SCOPE]

# z.enum(GRANTABLE_SCOPES): each element its own option issue at ["scopes", i], as Zod reports it.
_GrantableScope = Literal[tuple(GRANTABLE_SCOPES)]  # type: ignore[valid-type]


class CreateServiceAccountBody(ZodModel):
  name: Annotated[_Name, Field(description="Unique among the company's live service accounts; leading and trailing spaces are dropped.")]
  sponsor_user_id: Annotated[
    _Uuid | None, Field(description="The sponsor: an owner or admin member of the company. Defaults to the user of the calling key.")
  ] = None


class MintServiceAccountKeyBody(ZodModel):
  name: Annotated[_Name | None, Field(description="A label for this key. Defaults to the account's name.")] = None
  scopes: Annotated[
    list[_GrantableScope],  # type: ignore[valid-type]
    min_len(1),
    max_len(len(GRANTABLE_SCOPES)),
    Field(description="What the key may do. Each must be a scope the calling key holds itself; service_accounts:manage is never granted to a service account."),
  ]
  mode: Annotated[Literal["live", "test"] | None, Field(description="live (default) or test: a test key forces dry-run on every write.")] = None
  read_only: Annotated[ZBool | None, Field(description="true: the key may only read in the company, whatever its scopes. Default false.")] = None
  acknowledge_sod: Annotated[
    ZBool | None,
    Field(
      description="Required true when scopes combine a staging write scope with pending_operations:approve (segregation of duties): otherwise 409 API_KEY_SOD_CONFLICT."  # noqa: E501
    ),
  ] = None


class ServiceAccountV1Context(Protocol):
  """The slice of withApiV1's context (ApiV1Context) the service-account doors read."""

  request_id: str
  log: Logger
  session: AsyncSession
  user_id: Any
  scopes: list[str]
  company_id: Any
  service_account: ApiKeyServiceAccount | None
  actor: Any


def service_account_caller(ctx: ServiceAccountV1Context) -> ServiceAccountCaller:
  """The caller of a service-account door, from the v1 context."""
  actor = ctx.actor
  return ServiceAccountCaller(
    user_id=str(ctx.user_id),
    scopes=list(ctx.scopes),
    service_account=ctx.service_account,
    actor=CallerActor(type=actor.type, label=getattr(actor, "label", None)),
  )


async def service_account_failure_response(ctx: ServiceAccountV1Context, failure: ServiceAccountFailure) -> Response:
  """A domain refusal as the v1 error envelope."""
  return await v1_error_response_from_code(failure.code, ctx.log, request_id=ctx.request_id, **({"details": failure.details} if failure.details else {}))


async def service_account_gate(ctx: ServiceAccountV1Context) -> Response | None:
  """The gate every service-account route runs first: a person's key held by an owner or admin of the URL company.
  None when the caller may proceed, else the error response to return as-is."""
  refusal = await assert_can_manage_service_accounts(ctx.session, ctx.company_id, service_account_caller(ctx))
  if refusal is None:
    return None
  ctx.log.warn("service-account door refused the caller", {"code": refusal.code})
  return await service_account_failure_response(ctx, refusal)


SERVICE_ACCOUNT_GATE_ERROR_CODES: list[str] = [
  "UNAUTHORIZED",
  "INSUFFICIENT_SCOPE",
  "NOT_FOUND",
  "RATE_LIMITED",
  "SERVICE_ACCOUNT_KEY_NOT_PERMITTED",
  "SERVICE_ACCOUNT_ADMIN_REQUIRED",
  "SERVICE_ACCOUNT_SUSPENDED",
  "INTERNAL_ERROR",
]
"""Error codes every service-account route can answer, beside the wrapper's own."""

EXAMPLE_SERVICE_ACCOUNT: dict[str, Any] = {
  "id": "5b6c1d2e-0000-4000-8000-0000000000a1",
  "company_id": "8fd5b1f4-0000-4000-8000-000000000001",
  "name": "Nattlig fakturasynk",
  "sponsor_user_id": "3f2a9c10-0000-4000-8000-000000000002",
  "status": "active",
  "created_by": "3f2a9c10-0000-4000-8000-000000000002",
  "created_at": "2026-10-16T08:00:00Z",
  "revoked_at": None,
  "revoked_by": None,
}

EXAMPLE_SERVICE_ACCOUNT_KEY: dict[str, Any] = {
  "id": "7a1e0c55-0000-4000-8000-0000000000b1",
  "name": "Nattlig fakturasynk",
  "key_prefix": "gnubok_sk_Xb3kQ9aZ",
  "scopes": ["invoices:read", "invoices:write"],
  "mode": "live",
  "access": "read_write",
  "created_at": "2026-10-16T08:01:00Z",
  "last_used_at": None,
  "revoked_at": None,
}
