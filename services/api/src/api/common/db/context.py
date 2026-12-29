"""What the database's integrity and audit triggers know about the caller (PLAN.md section 4.1 step 3, 4.2).

Every transaction starts with `app.user_id`, `app.company_id`, `app.actor_type` and `app.actor_label` set
transaction-locally from the current `DBContext`, which the SQL functions `app.current_user_id()` and friends
read. The context comes from the session (`set_session_context`, what a request does once it knows its user)
or, failing that, from `db_context` (workers and scripts).

A context without a `user_id` that still acts for a person names them in `acting_user_id` (`app.acting_user_id`):
the audit triggers record them (`public.service_request_actor()`), and no permission check sees them.

Permission flags that the ported RPCs used to set (`gnubok.allow_delete` and the rest) are set with
`sanctioned`, for one block of work inside the current transaction.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import Connection, event, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

# The values audit_log.actor_type accepts (its CHECK constraint). RequestContext's `mcp` and `agent` actors are
# `mcp_oauth` and `agent_chat` here.
type ActorType = Literal["user", "api_key", "mcp_oauth", "cron", "system", "agent_chat", "service_account"]


@dataclass(frozen=True, slots=True)
class DBContext:
  user_id: UUID | None = None
  company_id: UUID | None = None
  actor_type: ActorType | None = None
  actor_label: str | None = None
  acting_user_id: UUID | None = None

  def settings(self) -> dict[str, str]:
    return {
      "app.user_id": str(self.user_id) if self.user_id else "",
      "app.company_id": str(self.company_id) if self.company_id else "",
      "app.actor_type": self.actor_type or "",
      "app.actor_label": self.actor_label or "",
      "app.acting_user_id": str(self.acting_user_id) if self.acting_user_id else "",
    }


_SESSION_KEY = "db_context"
_current: ContextVar[DBContext | None] = ContextVar("db_context", default=None)


@contextmanager
def db_context(ctx: DBContext) -> Iterator[DBContext]:
  """The context of every transaction begun inside the block, by any session without one of its own."""
  token = _current.set(ctx)
  try:
    yield ctx
  finally:
    _current.reset(token)


def current_db_context(session: Session | AsyncSession) -> DBContext | None:
  sync = session.sync_session if isinstance(session, AsyncSession) else session
  return sync.info.get(_SESSION_KEY) or _current.get()


async def set_session_context(session: AsyncSession, ctx: DBContext) -> None:
  """Make `ctx` the session's context, including for the transaction already open (a request has usually read
  the user before it knows the company)."""
  session.sync_session.info[_SESSION_KEY] = ctx
  if session.in_transaction():
    await session.execute(_SET_CONFIG, _params(ctx.settings()))


_SET_CONFIG = text("SELECT " + ", ".join(f"set_config('{name}', :{name.removeprefix('app.')}, true)" for name in DBContext().settings()))


def _params(settings: dict[str, str]) -> dict[str, str]:
  return {k.removeprefix("app."): v for k, v in settings.items()}


@event.listens_for(Session, "after_begin")
def _apply_context(session: Session, _transaction: SessionTransaction, connection: Connection) -> None:
  ctx = session.info.get(_SESSION_KEY) or _current.get()
  if ctx is not None:
    connection.execute(_SET_CONFIG, _params(ctx.settings()))


@asynccontextmanager
async def as_service(session: AsyncSession) -> AsyncIterator[None]:
  """The block's writes in one savepoint and without a session user, as Accounted's service role made them: a guard trigger that
  refuses an end user's own write lets the server's through. A savepoint opened inside the block has the user again
  (_apply_context), so run the writes directly in it."""
  set_user = text("SELECT set_config('app.user_id', :u, true)")
  async with session.begin_nested():
    user = await session.scalar(text("SELECT current_setting('app.user_id', true)"))
    await session.execute(set_user, {"u": ""})
    yield
    await session.execute(set_user, {"u": user or ""})


# The flags the integrity triggers honour, and the value each expects. app.sie_repair_job carries the id of the
# repair job instead (pass sie_repair_job=), and gnubok.support_sie_removal / gnubok.support_sie_renumber the id of
# the SIE import support removes or renumbers (support_sie_removal= / support_sie_renumber=; only
# api.bookkeeping.support_sie_removal passes them). gnubok.recording_signature carries the id of the signer whose signature
# is being recorded (recording_signature=; only api.signing.signature_record passes it).
SANCTION_FLAGS: dict[str, str] = {
  "gnubok.allow_delete": "true",
  "gnubok.allow_line_rattelse": "true",
  "gnubok.allow_metadata_rattelse": "true",
  "gnubok.allow_posted_cancel": "true",
  "gnubok.allow_supersede": "true",
  "gnubok.allow_dimension_retag": "true",
  "gnubok.allow_source_type_retag": "true",
  "gnubok.allow_correction_relink": "true",
  "gnubok.sandbox_cleanup": "true",
  "accounted.peppol_projection_update": "1",
  "gnubok.asset_component_derecognition": "on",
  "gnubok.asset_component_split": "on",
  "gnubok.asset_components_sync": "on",
  "gnubok.k3_transition_commit": "on",
  "gnubok.collections_rebook": "true",
  "gnubok.customer_loss_status": "true",
}


@asynccontextmanager
async def sanctioned(
  session: AsyncSession,
  *flags: str,
  sie_repair_job: UUID | None = None,
  support_sie_removal: UUID | None = None,
  support_sie_renumber: UUID | None = None,
  recording_signature: UUID | None = None,
) -> AsyncIterator[None]:
  """Set the given permission flags with SET LOCAL semantics for the block, as Accounted's RPCs did.

  Pending ORM changes are flushed before the flags are cleared, so the writes the block made are the ones the
  triggers see sanctioned."""
  unknown = [f for f in flags if f not in SANCTION_FLAGS]
  if unknown:
    raise ValueError(f"Unknown sanction flag(s): {', '.join(unknown)}")
  values: dict[str, str] = {f: SANCTION_FLAGS[f] for f in flags}
  if sie_repair_job is not None:
    values["app.sie_repair_job"] = str(sie_repair_job)
  if support_sie_removal is not None:
    values["gnubok.support_sie_removal"] = str(support_sie_removal)
  if support_sie_renumber is not None:
    values["gnubok.support_sie_renumber"] = str(support_sie_renumber)
  if recording_signature is not None:
    values["gnubok.recording_signature"] = str(recording_signature)
  if not values:
    raise ValueError("sanctioned() needs at least one flag")

  await _set_local(session, values)
  try:
    yield
    await session.flush()
  except BaseException:
    # The transaction may be aborted, and its rollback clears the flags anyway; the caller needs the original
    # error (a trigger's message), not the reset's. A savepoint rollback inside the block leaves it alive, so try.
    with suppress(Exception):
      await _set_local(session, dict.fromkeys(values, ""))
    raise
  await _set_local(session, dict.fromkeys(values, ""))


async def _set_local(session: AsyncSession, values: dict[str, str]) -> None:
  params: dict[str, Any] = {}
  calls = []
  for i, (name, value) in enumerate(values.items()):
    params[f"n{i}"], params[f"v{i}"] = name, value
    calls.append(f"set_config(:n{i}, :v{i}, true)")
  await session.execute(text("SELECT " + ", ".join(calls)), params)
