"""Service accounts: a non-human principal a company owns, with a human sponsor who answers for it (port of
src/lib/service-accounts/service.ts, with the create_service_account, create_service_account_key,
revoke_service_account and revoke_service_account_key RPCs it called; Accounted migration 20261016120000).

A service account belongs to one company and has a name and a sponsor, an owner or admin member of that company. It
acts through its own API keys (gnubok_sk_, api_keys.service_account_id). Such a key keeps user_id = the sponsor, so
every path that reads api_keys.user_id treats it as the sponsor, and the database pins it to the account's company.
Everything it writes records the actor `service_account` labelled with the account's name, acting for the sponsor.

The database holds the rules every door must agree on, in the kept triggers: the sponsor check and the single change
a row takes (service_accounts_guard), the revocation of the keys (service_accounts_revoke_keys), the key binding
(api_keys_guard_service_account), and the active-account predicate the key validation reads
(service_account_is_active). This module is the application half for the v1 doors (the owner/admin gate for reads,
the scope cap of a minted key, the secret shown once, the views) and the Python port of the four write RPCs: the
owner/admin re-check (service_account_actor_is_admin), the caps (25 live accounts per company, 5 live keys per
account) under the same locks, and the actor the audit trigger records.
"""

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.api_keys.scope_catalog import API_KEY_SCOPES, ApiKeyScope, find_stage_approve_conflict
from api.api_keys.service import ApiKeyMode, ApiKeyServiceAccount, generate_api_key
from api.common.db.context import current_db_context, set_session_context
from api.common.js_error import database_error_fields

SERVICE_ACCOUNT_ADMIN_ROLES: tuple[str, ...] = ("owner", "admin")
"""Roles that may manage service accounts and that a sponsor must hold."""

SERVICE_ACCOUNTS_MANAGE_SCOPE: ApiKeyScope = "service_accounts:manage"
"""The scope a v1 key needs to manage service accounts. Never granted to a service account's own key."""

MAX_LIVE_SERVICE_ACCOUNTS = 25
MAX_LIVE_SERVICE_ACCOUNT_KEYS = 5

type ServiceAccountStatus = Literal["active", "suspended", "revoked"]
"""active: may act. suspended: its sponsor is not an owner or admin of the company (or the company is archived), so
its keys are refused until that changes. revoked: final; its keys are revoked with it."""


@dataclass(slots=True)
class ServiceAccountKeyView:
  id: str
  name: str
  key_prefix: str
  scopes: list[str]
  mode: ApiKeyMode
  access: Literal["read_write", "read_only"]
  """read_only when minted with read_only: only read scopes apply in the company."""
  created_at: Any
  last_used_at: Any
  revoked_at: Any

  def to_dict(self) -> dict[str, Any]:
    return asdict(self)


@dataclass(slots=True)
class ServiceAccountView:
  id: str
  company_id: str
  name: str
  sponsor_user_id: str
  status: ServiceAccountStatus
  created_by: str
  created_at: Any
  revoked_at: Any
  revoked_by: str | None

  def to_dict(self) -> dict[str, Any]:
    return asdict(self)


@dataclass(slots=True)
class ServiceAccountDetailView(ServiceAccountView):
  keys: list[ServiceAccountKeyView] = field(default_factory=list)


@dataclass(slots=True)
class ServiceAccountSummary(ServiceAccountView):
  """One account for an overview: its view, who sponsors it by name, and how many keys it has."""

  sponsor_name: str | None = None
  """The sponsor's name, else their email; None when neither is on file."""
  live_key_count: int = 0
  """Keys that work (not revoked); 0 for a revoked account."""
  revoked_key_count: int = 0


@dataclass(frozen=True, slots=True)
class ServiceAccountFailure:
  """A domain refusal: a structured error code and its details."""

  code: str
  details: dict[str, Any] | None = None
  ok: Literal[False] = False


@dataclass(frozen=True, slots=True)
class ServiceAccountOk[T]:
  value: T
  ok: Literal[True] = True


type ServiceAccountResult[T] = ServiceAccountOk[T] | ServiceAccountFailure


@dataclass(frozen=True, slots=True)
class CallerActor:
  """The acting credential, stamped into the audit rows the writes leave."""

  type: str
  label: str | None = None


@dataclass(frozen=True, slots=True)
class ServiceAccountCaller:
  """Who is calling, through which key: a v1 route builds it from its context."""

  user_id: str
  scopes: list[str]
  """The calling key's scopes: a minted key can never hold more."""
  service_account: ApiKeyServiceAccount | None
  """The calling key's own service account, or None for a person's key."""
  actor: CallerActor


class ServiceAccountRpcError(Exception):
  """A RAISE of the service-account RPCs: the message (its code as the prefix) and the SQLSTATE."""

  def __init__(self, message: str, sqlstate: str) -> None:
    super().__init__(message)
    self.message = message
    self.code = sqlstate


# The refusals the database raises with the code as the message prefix (migration 20261016120000).
_DATABASE_CODES = frozenset(
  (
    "SERVICE_ACCOUNT_ADMIN_REQUIRED",
    "SERVICE_ACCOUNT_SPONSOR_INVALID",
    "SERVICE_ACCOUNT_LIMIT",
    "SERVICE_ACCOUNT_KEY_LIMIT",
    "SERVICE_ACCOUNT_NOT_FOUND",
    "SERVICE_ACCOUNT_REVOKED",
    "SERVICE_ACCOUNT_SUSPENDED",
  )
)


def _failure(code: str, details: dict[str, Any] | None = None) -> ServiceAccountFailure:
  return ServiceAccountFailure(code, details)


def _error_fields(error: object) -> tuple[str | None, str]:
  if isinstance(error, Mapping):
    code, message = error.get("code"), error.get("message")
  else:
    fields = database_error_fields(error)
    if fields:
      code, message = fields["code"], fields["message"]
    else:
      code, message = getattr(error, "code", None), getattr(error, "message", None)
  return (code if isinstance(code, str) else None), (message if isinstance(message, str) else "")


def service_account_database_failure(error: object) -> ServiceAccountFailure | None:
  """A database refusal mapped to its structured code, or None for anything else (which the caller re-raises as an
  internal error). Takes a driver error, a ServiceAccountRpcError or a `{code, message}` mapping."""
  if error is None:
    return None
  code, message = _error_fields(error)
  prefix = message.split(":", 1)[0].strip()
  if prefix in _DATABASE_CODES:
    return _failure(prefix)
  # The live-name unique index (service_accounts_live_name_key).
  if code == "23505":
    return _failure("SERVICE_ACCOUNT_NAME_TAKEN")
  return None


def _is_admin_role(role: str | None) -> bool:
  return (role or "") in SERVICE_ACCOUNT_ADMIN_ROLES


async def assert_can_manage_service_accounts(session: AsyncSession, company_id: UUID | str, caller: ServiceAccountCaller) -> ServiceAccountFailure | None:
  """The gate for every service-account door: a person's key (a service account never manages service accounts, its
  own or another), held by an owner or admin of the company. The write RPCs re-check the role in the database."""
  if caller.service_account is not None:
    return _failure("SERVICE_ACCOUNT_KEY_NOT_PERMITTED", {"service_account_id": caller.service_account.id})
  role = (
    await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": caller.user_id})
  ).scalar_one_or_none()
  if not _is_admin_role(role):
    return _failure("SERVICE_ACCOUNT_ADMIN_REQUIRED", {"required_roles": list(SERVICE_ACCOUNT_ADMIN_ROLES)})
  return None


_ACCOUNT_COLUMNS = "id, company_id, name, sponsor_user_id, created_by, created_at, revoked_at, revoked_by"


def _s(value: Any) -> Any:
  return str(value) if isinstance(value, UUID) else value


def _view(row: Mapping[str, Any], status: ServiceAccountStatus) -> ServiceAccountView:
  return ServiceAccountView(
    id=_s(row["id"]),
    company_id=_s(row["company_id"]),
    name=row["name"],
    sponsor_user_id=_s(row["sponsor_user_id"]),
    status=status,
    created_by=_s(row["created_by"]),
    created_at=row["created_at"],
    revoked_at=row["revoked_at"],
    revoked_by=_s(row["revoked_by"]),
  )


async def _with_status(session: AsyncSession, company_id: UUID | str, rows: Sequence[Mapping[str, Any]]) -> list[ServiceAccountView]:
  """Status of each account, the application mirror of service_account_is_active(): revoked when revoked; suspended
  when the company is archived or the sponsor is not an owner or admin member; active otherwise. The database decides
  whether a key is let through; this only reports it."""
  if not rows:
    return []
  sponsors = list(dict.fromkeys(_s(row["sponsor_user_id"]) for row in rows))
  members = (
    await session.execute(
      text("SELECT user_id, role FROM company_members WHERE company_id = :c AND user_id = ANY(CAST(:ids AS uuid[]))"), {"c": company_id, "ids": sponsors}
    )
  ).all()
  archived_at = (await session.execute(text("SELECT archived_at FROM companies WHERE id = :c"), {"c": company_id})).scalar_one_or_none()
  archived = bool(archived_at)
  roles = {str(m.user_id): m.role for m in members}
  out: list[ServiceAccountView] = []
  for row in rows:
    status: ServiceAccountStatus
    if row["revoked_at"]:
      status = "revoked"
    elif archived or not _is_admin_role(roles.get(_s(row["sponsor_user_id"]))):
      status = "suspended"
    else:
      status = "active"
    out.append(_view(row, status))
  return out


def _key_view(row: Mapping[str, Any], read_only_key_ids: set[str]) -> ServiceAccountKeyView:
  return ServiceAccountKeyView(
    id=_s(row["id"]),
    name=row["name"],
    key_prefix=row["key_prefix"],
    scopes=list(row["scopes"] or []),
    mode="test" if row["mode"] == "test" else "live",
    access="read_only" if _s(row["id"]) in read_only_key_ids else "read_write",
    created_at=row["created_at"],
    last_used_at=row["last_used_at"],
    revoked_at=row["revoked_at"],
  )


async def list_service_accounts(session: AsyncSession, company_id: UUID | str) -> list[ServiceAccountView]:
  """The company's service accounts, live first by creation, then the revoked ones."""
  rows = (
    (await session.execute(text(f"SELECT {_ACCOUNT_COLUMNS} FROM service_accounts WHERE company_id = :c ORDER BY created_at DESC, id ASC"), {"c": company_id}))
    .mappings()
    .all()
  )
  views = await _with_status(session, company_id, rows)
  return [v for v in views if v.status != "revoked"] + [v for v in views if v.status == "revoked"]


async def summarize_service_accounts(session: AsyncSession, company_id: UUID | str) -> list[ServiceAccountSummary]:
  """The company's service accounts for an overview (the MCP list tool): each account's view with its sponsor's name
  and its live and revoked key counts. Never a secret: keys are only counted."""
  accounts = await list_service_accounts(session, company_id)
  if not accounts:
    return []
  ids = [a.id for a in accounts]
  sponsors = list(dict.fromkeys(a.sponsor_user_id for a in accounts))
  # Revoked keys accumulate for as long as the accounts are kept; one SELECT has no PostgREST page cap to page past.
  keys = (
    await session.execute(
      text("""
        SELECT id, service_account_id, revoked_at FROM api_keys
         WHERE company_id = :c AND service_account_id = ANY(CAST(:ids AS uuid[]))
         ORDER BY id ASC
      """),
      {"c": company_id, "ids": ids},
    )
  ).all()
  profiles = (await session.execute(text("SELECT id, full_name, email FROM profiles WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": sponsors})).all()
  names: dict[str, str | None] = {}
  for p in profiles:
    full_name = (p.full_name or "").strip()
    email = (p.email or "").strip()
    names[str(p.id)] = full_name or email or None
  live: dict[str, int] = {}
  revoked: dict[str, int] = {}
  for key in keys:
    counts = revoked if key.revoked_at else live
    counts[str(key.service_account_id)] = counts.get(str(key.service_account_id), 0) + 1
  return [
    ServiceAccountSummary(
      **{f: getattr(a, f) for f in ServiceAccountView.__dataclass_fields__},
      sponsor_name=names.get(a.sponsor_user_id),
      live_key_count=live.get(a.id, 0),
      revoked_key_count=revoked.get(a.id, 0),
    )
    for a in accounts
  ]


async def _load_account(session: AsyncSession, company_id: UUID | str, service_account_id: UUID | str) -> Mapping[str, Any] | None:
  return (
    (
      await session.execute(
        text(f"SELECT {_ACCOUNT_COLUMNS} FROM service_accounts WHERE company_id = :c AND id = :id"), {"c": company_id, "id": service_account_id}
      )
    )
    .mappings()
    .first()
  )


async def _load_keys(
  session: AsyncSession, company_id: UUID | str, service_account_id: UUID | str, key_id: UUID | str | None = None
) -> list[ServiceAccountKeyView]:
  only_key = " AND id = :k" if key_id is not None else ""
  rows = (
    (
      await session.execute(
        text(f"""
          SELECT id, name, key_prefix, scopes, mode, created_at, last_used_at, revoked_at, service_account_id
            FROM api_keys
           WHERE company_id = :c AND service_account_id = :sa{only_key}
           ORDER BY created_at DESC
        """),
        {"c": company_id, "sa": service_account_id, **({"k": key_id} if key_id is not None else {})},
      )
    )
    .mappings()
    .all()
  )
  if not rows:
    return []
  read_only = {
    str(r)
    for r in (
      await session.execute(
        text("SELECT api_key_id FROM api_key_companies WHERE api_key_id = ANY(CAST(:ids AS uuid[])) AND company_id = :c AND access = 'read'"),
        {"ids": [r["id"] for r in rows], "c": company_id},
      )
    ).scalars()
  }
  return [_key_view(r, read_only) for r in rows]


async def get_service_account(session: AsyncSession, company_id: UUID | str, service_account_id: UUID | str) -> ServiceAccountDetailView | None:
  """One account with its keys (never their secrets), or None when it is not the company's."""
  row = await _load_account(session, company_id, service_account_id)
  if row is None:
    return None
  [view] = await _with_status(session, company_id, [row])
  keys = await _load_keys(session, company_id, service_account_id)
  return ServiceAccountDetailView(**{f: getattr(view, f) for f in ServiceAccountView.__dataclass_fields__}, keys=keys)


# ---------------------------------------------------------------------------
# The write RPCs (python_service ports). Each ran in a PostgREST transaction of its own and set the audit actor for
# it (gnubok.actor_*, app.actor_* here); inside a request the actor is set around the write and the request's own
# actor is back after it.


async def _actor_is_admin(session: AsyncSession, company_id: UUID | str, user_id: UUID | str) -> bool:
  """service_account_actor_is_admin: the user is an owner or admin of the (non-archived) company."""
  return bool(
    (
      await session.execute(
        text("""
          SELECT EXISTS (
            SELECT 1 FROM company_members cm
              JOIN companies c ON c.id = cm.company_id AND c.archived_at IS NULL
             WHERE cm.company_id = :c AND cm.user_id = :u AND cm.role IN ('owner', 'admin'))
        """),
        {"c": company_id, "u": user_id},
      )
    ).scalar_one()
  )


_SET_ACTOR = text("SELECT set_config('app.actor_type', :t, true), set_config('app.actor_label', :l, true)")


@asynccontextmanager
async def _rpc_write(session: AsyncSession, actor_type: str | None, actor_label: str | None, *, service_path: bool = False) -> AsyncIterator[None]:
  """The writes of one RPC: in a savepoint, so a refusal (a guard trigger, the live-name unique index) leaves the
  caller's transaction usable as the RPC's own transaction did, with the actor the RPC was handed (gnubok.actor_*,
  app.actor_* here) set for them. The savepoint begins with the request's context (api.common.db.context), so the
  RPC's settings go inside it, and the request's own are set again after it.

  `service_path`: the RPC ran on the service role, with no session user. api_keys_guard_service_account refuses a
  service-account key written from a user session ("minted only through the service-account API"), and this port is
  that API, so its key is written with app.user_id cleared."""
  try:
    async with session.begin_nested():
      await session.execute(_SET_ACTOR, {"t": actor_type or "", "l": actor_label or ""})
      if service_path:
        await session.execute(text("SELECT set_config('app.user_id', '', true)"))
      yield
  finally:
    ctx = current_db_context(session)
    if ctx is not None:
      await set_session_context(session, ctx)
    else:
      await session.execute(_SET_ACTOR, {"t": "", "l": ""})
      if service_path:
        await session.execute(text("SELECT set_config('app.user_id', '', true)"))


async def create_service_account_rpc(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  name: str,
  sponsor_user_id: UUID | str,
  created_by: UUID | str,
  actor_type: str | None = None,
  actor_label: str | None = None,
) -> Mapping[str, Any]:
  """Port of the create_service_account RPC."""
  if not await _actor_is_admin(session, company_id, created_by):
    raise ServiceAccountRpcError("SERVICE_ACCOUNT_ADMIN_REQUIRED: only an owner or admin may create a service account", "42501")

  # One creation at a time per company, so the cap below holds.
  await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('service-accounts:' || CAST(:c AS text), 0))"), {"c": str(company_id)})

  live = (await session.execute(text("SELECT count(*) FROM service_accounts WHERE company_id = :c AND revoked_at IS NULL"), {"c": company_id})).scalar_one()
  if live >= MAX_LIVE_SERVICE_ACCOUNTS:
    raise ServiceAccountRpcError("SERVICE_ACCOUNT_LIMIT: a company has at most 25 live service accounts", "54000")

  async with _rpc_write(session, actor_type, actor_label):
    result = await session.execute(
      text(f"INSERT INTO service_accounts (company_id, name, sponsor_user_id, created_by) VALUES (:c, btrim(:n), :s, :b) RETURNING {_ACCOUNT_COLUMNS}"),
      {"c": company_id, "n": name, "s": sponsor_user_id, "b": created_by},
    )
    row = result.mappings().one()
  return row


async def create_service_account_key_rpc(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  service_account_id: UUID | str,
  key_hash: str,
  key_prefix: str,
  name: str | None,
  scopes: list[str] | None,
  mode: str | None,
  read_only: bool,
  sod_acknowledged_at: datetime | None,
  created_by: UUID | str,
  actor_type: str | None = None,
  actor_label: str | None = None,
) -> UUID:
  """Port of the create_service_account_key RPC."""
  if not await _actor_is_admin(session, company_id, created_by):
    raise ServiceAccountRpcError("SERVICE_ACCOUNT_ADMIN_REQUIRED: only an owner or admin may mint a service-account key", "42501")
  if not scopes:
    raise ServiceAccountRpcError("create_service_account_key: at least one scope is required", "22023")

  # The row lock serialises mints per account, so the key cap holds.
  account = (
    (
      await session.execute(
        text("SELECT id, company_id, name, sponsor_user_id, revoked_at FROM service_accounts WHERE id = :id AND company_id = :c FOR UPDATE"),
        {"id": service_account_id, "c": company_id},
      )
    )
    .mappings()
    .first()
  )
  if account is None:
    raise ServiceAccountRpcError("SERVICE_ACCOUNT_NOT_FOUND: no such service account in this company", "P0002")
  if account["revoked_at"] is not None:
    raise ServiceAccountRpcError("SERVICE_ACCOUNT_REVOKED: the service account is revoked", "55000")
  if not (await session.execute(text("SELECT public.service_account_is_active(:id)"), {"id": account["id"]})).scalar_one():
    raise ServiceAccountRpcError("SERVICE_ACCOUNT_SUSPENDED: the sponsor is no longer an owner or admin of the company", "55000")

  live = (
    await session.execute(text("SELECT count(*) FROM api_keys WHERE service_account_id = :id AND revoked_at IS NULL"), {"id": account["id"]})
  ).scalar_one()
  if live >= MAX_LIVE_SERVICE_ACCOUNT_KEYS:
    raise ServiceAccountRpcError("SERVICE_ACCOUNT_KEY_LIMIT: a service account has at most 5 live keys", "54000")

  async with _rpc_write(session, actor_type, actor_label, service_path=True):
    key_id = (
      await session.execute(
        text("""
          INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, scopes, mode, service_account_id,
                                sod_acknowledged_at, sod_acknowledged_by)
          VALUES (:u, :c, :h, :p, COALESCE(NULLIF(btrim(:n), ''), :account_name), :s, COALESCE(:m, 'live'), :sa,
                  :sod_at, CASE WHEN CAST(:sod_at AS timestamptz) IS NULL THEN NULL ELSE CAST(:by AS uuid) END)
          RETURNING id
        """),
        {
          "u": account["sponsor_user_id"],
          "c": account["company_id"],
          "h": key_hash,
          "p": key_prefix,
          "n": name,
          "account_name": account["name"],
          "s": scopes,
          "m": mode,
          "sa": account["id"],
          "sod_at": sod_acknowledged_at,
          "by": str(created_by),
        },
      )
    ).scalar_one()
    await session.execute(
      text("INSERT INTO api_key_companies (api_key_id, company_id, access) VALUES (:k, :c, :a)"),
      {"k": key_id, "c": account["company_id"], "a": "read" if read_only else "write"},
    )
  return key_id


async def revoke_service_account_rpc(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  service_account_id: UUID | str,
  revoked_by: UUID | str,
  actor_type: str | None = None,
  actor_label: str | None = None,
) -> Mapping[str, Any] | None:
  """Port of the revoke_service_account RPC: None for an account that is not the company's."""
  if not await _actor_is_admin(session, company_id, revoked_by):
    raise ServiceAccountRpcError("SERVICE_ACCOUNT_ADMIN_REQUIRED: only an owner or admin may revoke a service account", "42501")

  row = (
    (
      await session.execute(
        text(f"SELECT {_ACCOUNT_COLUMNS} FROM service_accounts WHERE id = :id AND company_id = :c FOR UPDATE"), {"id": service_account_id, "c": company_id}
      )
    )
    .mappings()
    .first()
  )
  if row is None:
    return None
  if row["revoked_at"] is not None:
    return row

  async with _rpc_write(session, actor_type, actor_label):
    result = await session.execute(
      text(f"UPDATE service_accounts SET revoked_at = now(), revoked_by = :by WHERE id = :id RETURNING {_ACCOUNT_COLUMNS}"),
      {"by": revoked_by, "id": service_account_id},
    )
    row = result.mappings().one()
  return row


async def revoke_service_account_key_rpc(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  service_account_id: UUID | str,
  api_key_id: UUID | str,
  revoked_by: UUID | str,
  actor_type: str | None = None,
  actor_label: str | None = None,
) -> datetime | None:
  """Port of the revoke_service_account_key RPC: the key's revoked_at, or None for a key that is not the account's."""
  if not await _actor_is_admin(session, company_id, revoked_by):
    raise ServiceAccountRpcError("SERVICE_ACCOUNT_ADMIN_REQUIRED: only an owner or admin may revoke a service-account key", "42501")

  found = (
    await session.execute(
      text("SELECT revoked_at FROM api_keys WHERE id = :k AND service_account_id = :sa AND company_id = :c FOR UPDATE"),
      {"k": api_key_id, "sa": service_account_id, "c": company_id},
    )
  ).first()
  if found is None:
    return None
  if found.revoked_at is not None:
    return found.revoked_at

  async with _rpc_write(session, actor_type, actor_label):
    revoked_at = (await session.execute(text("UPDATE api_keys SET revoked_at = now() WHERE id = :k RETURNING revoked_at"), {"k": api_key_id})).scalar_one()
  return revoked_at


async def _rpc[T](call: Any) -> T | ServiceAccountFailure:
  """Await an RPC port; a refusal the domain names becomes its failure, anything else is re-raised."""
  try:
    return await call
  except (ServiceAccountRpcError, DBAPIError) as e:
    refusal = service_account_database_failure(e)
    if refusal is not None:
      return refusal
    raise


# ---------------------------------------------------------------------------
# The doors' operations.


async def create_service_account(
  session: AsyncSession, company_id: UUID | str, caller: ServiceAccountCaller, *, name: str, sponsor_user_id: str | None = None
) -> ServiceAccountResult[ServiceAccountView]:
  """Create a service account. The sponsor defaults to the calling key's user, who is an owner or admin (the gate); a
  named sponsor must be one too, which the database checks."""
  row = await _rpc(
    create_service_account_rpc(
      session,
      company_id=company_id,
      name=name,
      sponsor_user_id=sponsor_user_id or caller.user_id,
      created_by=caller.user_id,
      actor_type=caller.actor.type,
      actor_label=caller.actor.label,
    )
  )
  if isinstance(row, ServiceAccountFailure):
    return row
  [view] = await _with_status(session, company_id, [row])  # type: ignore[list-item]
  return ServiceAccountOk(view)


async def revoke_service_account(
  session: AsyncSession, company_id: UUID | str, caller: ServiceAccountCaller, service_account_id: UUID | str
) -> ServiceAccountResult[ServiceAccountView]:
  """Revoke an account and with it every key it has. Idempotent. The database half re-checks that the caller is an
  owner or admin: the v1 door, the MCP approval and an approval in the app all reach the same code."""
  row = await _rpc(
    revoke_service_account_rpc(
      session,
      company_id=company_id,
      service_account_id=service_account_id,
      revoked_by=caller.user_id,
      actor_type=caller.actor.type,
      actor_label=caller.actor.label,
    )
  )
  if isinstance(row, ServiceAccountFailure):
    return row
  if row is None:
    return _failure("SERVICE_ACCOUNT_NOT_FOUND", {"service_account_id": str(service_account_id)})
  [view] = await _with_status(session, company_id, [row])  # type: ignore[list-item]
  return ServiceAccountOk(view)


def scopes_not_held(requested: Sequence[str], held: Sequence[str]) -> list[str]:
  """Scopes a minted key may not get: anything the calling key does not hold itself. The sponsor is an owner or
  admin, which every scope is within, so the cap that bites is the caller's own grant: no key can hand out more than
  it has. service_accounts:manage is refused before this, by the schema."""
  grant = set(held)
  return [scope for scope in requested if scope not in grant]


@dataclass(frozen=True, slots=True)
class MintKeyInput:
  scopes: list[str]
  name: str | None = None
  mode: str | None = None
  read_only: bool = False
  """Only read scopes apply in the company (api_key_companies.access = 'read')."""
  acknowledge_sod: bool = False
  """The caller saw the stage+approve segregation-of-duties warning and goes ahead."""


@dataclass(frozen=True, slots=True)
class MintedKey:
  key: ServiceAccountKeyView
  secret: str
  sod_acknowledged: bool


async def mint_service_account_key(
  session: AsyncSession, company_id: UUID | str, caller: ServiceAccountCaller, service_account_id: UUID | str, data: MintKeyInput
) -> ServiceAccountResult[MintedKey]:
  """Mint a key for an active account. Answers the key's view and its secret, which is shown this once and stored
  only as its SHA-256."""
  unique = list(dict.fromkeys(data.scopes))
  scopes = [scope for scope in unique if scope in API_KEY_SCOPES]
  if not scopes or len(scopes) != len(unique):
    return _failure("API_KEY_SCOPE_INVALID", {"received": list(data.scopes)})
  if SERVICE_ACCOUNTS_MANAGE_SCOPE in scopes:
    return _failure("SERVICE_ACCOUNT_KEY_NOT_PERMITTED", {"scope": SERVICE_ACCOUNTS_MANAGE_SCOPE})
  not_held = scopes_not_held(scopes, caller.scopes)
  if not_held:
    return _failure("SERVICE_ACCOUNT_SCOPE_NOT_HELD", {"not_held": not_held})

  conflicting_scope = find_stage_approve_conflict(scopes)
  if conflicting_scope and not data.acknowledge_sod:
    return _failure("API_KEY_SOD_CONFLICT", {"conflicting_scope": conflicting_scope, "approve_scope": "pending_operations:approve"})

  mode: ApiKeyMode = "test" if data.mode == "test" else "live"
  key, key_hash, prefix = generate_api_key(mode)
  key_id = await _rpc(
    create_service_account_key_rpc(
      session,
      company_id=company_id,
      service_account_id=service_account_id,
      key_hash=key_hash,
      key_prefix=prefix,
      name=data.name,
      scopes=scopes,
      mode=mode,
      read_only=data.read_only is True,
      sod_acknowledged_at=datetime.now(UTC) if conflicting_scope else None,
      created_by=caller.user_id,
      actor_type=caller.actor.type,
      actor_label=caller.actor.label,
    )
  )
  if isinstance(key_id, ServiceAccountFailure):
    return key_id

  views = await _load_keys(session, company_id, service_account_id, key_id)  # type: ignore[arg-type]
  # The key exists: a failed read-back still answers what the call knows.
  fallback = ServiceAccountKeyView(
    id=str(key_id),
    name=data.name or "",
    key_prefix=prefix,
    scopes=scopes,
    mode=mode,
    access="read_only" if data.read_only else "read_write",
    created_at=datetime.now(UTC).isoformat(),
    last_used_at=None,
    revoked_at=None,
  )
  return ServiceAccountOk(MintedKey(views[0] if views else fallback, key, bool(conflicting_scope)))


async def revoke_service_account_key(
  session: AsyncSession, company_id: UUID | str, caller: ServiceAccountCaller, service_account_id: UUID | str, key_id: UUID | str
) -> ServiceAccountResult[ServiceAccountKeyView]:
  """Revoke one key of an account. Idempotent."""
  revoked_at = await _rpc(
    revoke_service_account_key_rpc(
      session,
      company_id=company_id,
      service_account_id=service_account_id,
      api_key_id=key_id,
      revoked_by=caller.user_id,
      actor_type=caller.actor.type,
      actor_label=caller.actor.label,
    )
  )
  if isinstance(revoked_at, ServiceAccountFailure):
    return revoked_at
  if not revoked_at:
    return _failure("SERVICE_ACCOUNT_KEY_NOT_FOUND", {"service_account_id": str(service_account_id), "key_id": str(key_id)})
  views = await _load_keys(session, company_id, service_account_id, key_id)
  if not views:
    raise RuntimeError("revoked key not readable")
  return ServiceAccountOk(views[0])
