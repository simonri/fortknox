"""Agent services. Stubs for the parts other modules need before agent is ported (PLAN 4.10)."""

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

# src/lib/worklist/types.ts NEEDS_DOC_SOURCE_TYPES: the journal source types whose posted entries need underlag (the
# missing-document surfaces verifikat_without_documents and transactions_without_documents share this list). A value
# stub (RULINGS ruling 1): agent owns the worklist and replaces this line when it ports types.ts.
NEEDS_DOC_SOURCE_TYPES: tuple[str, ...] = (
  "manual",
  "bank_transaction",
  "supplier_invoice_registered",
  "supplier_invoice_paid",
  "supplier_invoice_cash_payment",
  "import",
  "webshop_order",
  "inbox_item",
)


@dataclass(frozen=True, slots=True)
class TicSnapshotResult:
  """src/lib/agent/composer/tic-fetch.ts TicSnapshotResult: the company's TIC snapshot and where it came from."""

  snapshot: dict[str, Any] | None
  source: Literal["cached", "fetched", "fallback"]


async def ensure_tic_snapshot(
  session: AsyncSession, user_id: UUID | str, company_id: UUID | str, *, upgrade_v1: bool = False, timeout_ms: int = 5_000
) -> TicSnapshotResult:
  """src/lib/agent/composer/tic-fetch.ts ensureTicSnapshot: the cached companies.tic_snapshot while fresher than 7
  days (and not a v1 shape when upgrade_v1), else a live TIC /profile fetch persisted on the company ('fetched'), else
  'fallback' with whatever was cached. Accounted's cookieHeader/origin self-fetch parameters have no counterpart: the
  agent module calls the TIC service directly. Accounted passed the caller's RLS-scoped client, which the port must
  replace with predicates on user_id: the companies read finds the row only when user_id is a member of the company
  (caller_is_company_member; otherwise 'fallback' with no cache and no fetch), and the tic_snapshot persist matches
  only when user_id is owner/admin (the companies_update policy, user_is_company_admin), so a plain member still gets
  the fetched snapshot back but writes nothing."""
  raise PortStub("src/lib/agent/composer/tic-fetch.ts:ensureTicSnapshot")


async def check_and_increment_agent_quota(session: AsyncSession, user_id: UUID | str, minute_max: int, day_max: int) -> dict[str, Any]:
  """The `check_and_increment_agent_quota` RPC (db_objects: agent, python_service): atomic per-user minute and day
  quota in agent_rate_counters, answering `{ok}` or `{ok: false, scope, retry_after_sec}`."""
  raise PortStub("function:check_and_increment_agent_quota")


async def community_item_stats(session: AsyncSession) -> list[dict[str, Any]]:
  """The `community_item_stats()` RPC (db_objects: agent, python_service): one row per live, top-level community atom
  (atom_id, kind, author, author_shared, author_verified, votes, used_by, industries), ordered by atom_id. A published
  submission's kind and author win over the atom's trigger_signals."""
  raise PortStub("function:community_item_stats")


# src/lib/worklist/types.ts:NEEDS_DOC_SOURCE_TYPES (stub: value copied verbatim, order kept, RULINGS ruling 1; pinned
# by tests/parity/bookkeeping/test_parity_owner_values.py): the source types whose posted verifikat need an underlag.
NEEDS_DOC_SOURCE_TYPES: tuple[str, ...] = (
  "manual",
  "bank_transaction",
  "supplier_invoice_registered",
  "supplier_invoice_paid",
  "supplier_invoice_cash_payment",
  "import",
  "webshop_order",
  "inbox_item",
)


def session_failure_response(outcome: Any, log: Any, request_id: str) -> Any:
  """src/lib/operations/session.ts sessionFailureResponse: an operation's failure in the dashboard's error envelope
  (errorResponse for a thrown error, else errorResponseFromCode with its code, details and messageSv)."""
  raise PortStub("src/lib/operations/session.ts:sessionFailureResponse")


async def require_company_admin(session: AsyncSession, user_id: UUID, company_id: UUID, message_sv: str) -> Any | None:
  """src/lib/operations/access.ts requireCompanyAdmin: None when the caller is owner/admin of the company (the
  getCompanyRole membership read), else the failure outcome {ok: false, code: 'FORBIDDEN', messageSv, details:
  {required_roles: ['owner', 'admin']}}."""
  raise PortStub("src/lib/operations/access.ts:requireCompanyAdmin")


def is_agents_page_enabled(company_id: str | None) -> bool:
  """src/lib/agent-skills/flag.ts isAgentsPageEnabled: the /agents page rollout. AGENTS_PAGE_COMPANY_IDS unset is on
  everywhere but production, '*' is on for every company, else a comma-separated allowlist (no company: off)."""
  raise PortStub("src/lib/agent-skills/flag.ts:isAgentsPageEnabled")
