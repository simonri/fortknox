"""Scoped reads (PLAN 4.2): what Accounted's RLS did for a signed-in user's ORM statements.

Accounted's RLS (`company_id IN (SELECT public.user_company_ids())`) limited every query of a signed-in user to their
own companies. Fortknox has no RLS (PLAN 4.1 step 4). Instead, while a session carries a company scope, a
`do_orm_execute` hook adds `with_loader_criteria(CompanyScoped, company_id == <scope>)` to every ORM SELECT, UPDATE
and DELETE, so rows of any other company are invisible to reads and untouched by writes.

- A request gets its scope from `with_route_context` once the active company is resolved (`scope_session`); a worker
  or script that acts for one company enters `company_scope` or calls `scope_session` itself.
- `text()` SQL and Core statements on `Table` objects are not rewritten: repositories keep filtering on company_id
  explicitly, as Accounted's queries did on top of RLS (defense in depth).
- Cross-company work inside a scope (byrå portfolio, team sync, the storage proxy's row lookup, crons) runs in
  `async with unscoped(reason=...)`. `scripts/check.sh` fails on `unscoped(` outside the files listed in
  `scripts/unscoped-allowlist.txt`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import Delete, Select, Update, event, false, literal_column
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session, with_loader_criteria
from sqlalchemy.orm.util import LoaderCriteriaOption

from api.common.db import DBContext, current_db_context, set_session_context
from api.companies.permissions import invoicer_company_ids, is_company_member
from api.models.base import CompanyScoped
from api.models.tenancy import CompanyMember

log = structlog.get_logger("api.companies.scoping")

_SCOPE_KEY = "company_scope"
# The reason of the innermost `unscoped` block, or None outside one.
_unscoped_reason: ContextVar[str | None] = ContextVar("unscoped_reason", default=None)

# The CompanyScoped tables the invoicer role reads (the *_select_invoicer policies, 20261027130000), of company_members only
# its own row. invoice_items has no company_id and is reached through its invoice.
_INVOICER_TABLES = frozenset(
  {"invoices", "customers", "articles", "sales_orders", "sales_order_items", "fiscal_periods", "company_settings", "company_members"}
)


@dataclass(frozen=True, slots=True)
class CompanyScope:
  """The company a session's ORM statements are limited to. `company_id` None scopes to nothing: a user who is not a
  member of the company they named sees no CompanyScoped row, as RLS showed them none. `invoicer_id` is the user when
  they are the company's invoicer: they read the invoicing tables only, and write nothing."""

  company_id: UUID | None
  invoicer_id: UUID | None = None


def _sync(session: Session | AsyncSession) -> Session:
  return session.sync_session if isinstance(session, AsyncSession) else session


def active_scope(session: Session | AsyncSession) -> CompanyScope | None:
  """The session's scope, or None when its statements are not scoped (no scope set, or inside `unscoped`)."""
  if _unscoped_reason.get() is not None:
    return None
  return _sync(session).info.get(_SCOPE_KEY)


def scope_session(session: Session | AsyncSession, company_id: UUID | None) -> None:
  """Scope the session's ORM statements to `company_id` from now on (None: to no company at all). The caller has
  already verified the membership (with_route_context resolves the active company through it)."""
  _sync(session).info[_SCOPE_KEY] = CompanyScope(company_id)


def clear_scope(session: Session | AsyncSession) -> None:
  _sync(session).info.pop(_SCOPE_KEY, None)


@asynccontextmanager
async def company_scope(session: AsyncSession, user_id: UUID, company_id: UUID) -> AsyncIterator[None]:
  """Run the block's statements as `user_id` (app.user_id/app.company_id for the triggers) with ORM statements scoped
  to `company_id`: CompanyScoped rows of any other company are invisible to SELECT and untouched by UPDATE and DELETE,
  as RLS made them. An invoicer reads only the invoicing tables. If the user is not a member of `company_id`, nothing
  CompanyScoped is visible at all.

  The previous scope and database context are restored when the block ends."""
  sync = _sync(session)
  previous_scope = sync.info.get(_SCOPE_KEY)
  previous_ctx = current_db_context(session)
  if await is_company_member(session, company_id, user_id):
    scope = CompanyScope(company_id)
  elif company_id in await invoicer_company_ids(session, user_id):
    scope = CompanyScope(company_id, invoicer_id=user_id)
  else:
    scope = CompanyScope(None)
  await set_session_context(session, DBContext(user_id=user_id, company_id=company_id, actor_type="user"))
  sync.info[_SCOPE_KEY] = scope
  try:
    yield
  finally:
    if previous_scope is None:
      sync.info.pop(_SCOPE_KEY, None)
    else:
      sync.info[_SCOPE_KEY] = previous_scope
    await set_session_context(session, previous_ctx or DBContext())


@contextmanager
def _unscoped_block(reason: str) -> Iterator[None]:
  if not reason or not reason.strip():
    raise ValueError("unscoped() needs a reason")
  token = _unscoped_reason.set(reason)
  try:
    yield
  finally:
    _unscoped_reason.reset(token)


@asynccontextmanager
async def unscoped(*, reason: str) -> AsyncIterator[None]:
  """Lift the company scope for the block: its ORM statements see every company's rows. Only for work that is
  cross-company by design (crons, the byrå portfolio, team sync, sandbox cleanup); `reason` says which, and is logged.
  Allowed only in the files of scripts/unscoped-allowlist.txt (scripts/check.sh)."""
  with _unscoped_block(reason):
    log.debug("unscoped block", reason=reason)
    yield


def _company_column(cls: Any) -> Any:
  """The entity's company_id. SQLAlchemy first runs the criteria lambda against the mixin itself, which declares
  no column (each model declares its own), so it gets a stand-in of the same name; every mapped entity has the real
  one."""
  return cls.company_id if hasattr(cls, "company_id") else literal_column("company_id")


def _invoicer_criteria(cls: Any, company_id: UUID) -> Any:
  table = getattr(cls, "__tablename__", None)
  return _company_column(cls) == company_id if table is None or table in _INVOICER_TABLES else false()


def _scope_criteria(scope: CompanyScope, *, reads: bool) -> list[LoaderCriteriaOption]:
  company_id, invoicer_id = scope.company_id, scope.invoicer_id
  if company_id is None or (invoicer_id is not None and not reads):
    return [with_loader_criteria(CompanyScoped, lambda cls: false(), include_aliases=True)]
  if invoicer_id is not None:
    return [
      with_loader_criteria(CompanyScoped, lambda cls: _invoicer_criteria(cls, company_id), include_aliases=True),
      with_loader_criteria(CompanyMember, CompanyMember.user_id == invoicer_id, include_aliases=True),
    ]
  return [with_loader_criteria(CompanyScoped, lambda cls: _company_column(cls) == company_id, include_aliases=True)]


@event.listens_for(Session, "do_orm_execute")
def _scope_orm_statement(state: ORMExecuteState) -> None:
  if not (state.is_select or state.is_update or state.is_delete):
    return
  if not isinstance(state.statement, Select | Update | Delete):
    return
  scope = active_scope(state.session)
  if scope is None:
    return
  state.statement = state.statement.options(*_scope_criteria(scope, reads=state.is_select))


class CrossTenantWriteError(Exception):
  """An ORM flush inside a company scope would write a CompanyScoped row of another company: what the policies'
  WITH CHECK (company_id IN user_company_ids() / = current_active_company_id()) refused, or any row at all as an
  invoicer."""


@event.listens_for(Session, "before_flush")
def _refuse_cross_tenant_writes(session: Session, _flush_context: object, _instances: object) -> None:
  scope = active_scope(session)
  if scope is None:
    return
  for obj in (*session.new, *session.dirty, *(session.deleted if scope.invoicer_id is not None else ())):
    if isinstance(obj, CompanyScoped) and scope.invoicer_id is not None:
      raise CrossTenantWriteError(f"{type(obj).__name__} written by an invoicer: the role has no write access")
    if isinstance(obj, CompanyScoped) and getattr(obj, "company_id", None) != scope.company_id:
      company = getattr(obj, "company_id", None)
      raise CrossTenantWriteError(f"{type(obj).__name__} of company {company} written in the scope of {scope.company_id}")
