"""Onboarding services. Stubs for the parts other modules need before onboarding is ported (PLAN 4.10)."""

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def claim_sandbox_seed(session: AsyncSession, user_id: UUID) -> dict[str, Any]:
  """The `claim_sandbox_seed()` RPC (db_objects: onboarding, python_service), for the calling user (auth.uid()).

  Refuses a user who is not anonymous ('Sandbox requires an anonymous user', 42501). Answers `{status: 'busy'}`
  while a running attempt is younger than 15 minutes, `{status: 'complete', company_id}` once seeded, and otherwise
  archives the previous sandbox company (keeping its partial data), creates a fresh 'Sandlådan Konsult' sandbox
  company and answers `{status: 'running', company_id, attempt_id}`."""
  raise PortStub("function:claim_sandbox_seed")


async def finish_sandbox_seed(session: AsyncSession, user_id: UUID, attempt_id: UUID, success: bool) -> bool:
  """The `finish_sandbox_seed(p_attempt_id, p_success)` RPC (db_objects: onboarding, python_service): marks the
  caller's running attempt complete or failed; False when no running attempt has that id."""
  raise PortStub("function:finish_sandbox_seed")


def should_arm_books_gate(*, team_kind: str | None, has_live_company: bool | None) -> bool:
  """src/lib/onboarding/books-gate.ts shouldArmBooksGate: whether creating a company arms the first-session books
  gate: only a first company (has_live_company is False) on a non-byrå team, and only while the gate is enabled."""
  raise PortStub("src/lib/onboarding/books-gate.ts:shouldArmBooksGate")


# src/lib/onboarding/books-gate.ts:BOOKS_GATE_COOKIE (stub value, copied verbatim; onboarding replaces it with the real
# port).
BOOKS_GATE_COOKIE = "gnubok-books-gate"


@dataclass(frozen=True, slots=True)
class BooksGateDecision:
  """books-gate.ts BooksGateDecision: `pass`, or `redirect` to `to`."""

  action: Literal["pass", "redirect"]
  to: str | None = None


def decide_books_gate(*, pathname: str, search: str, cookie_company_id: str | None, active_company_id: str | None) -> BooksGateDecision:
  """The first-session books gate (issue #2438): while the gate cookie names the active company, dashboard paths
  redirect to /onboarding/books (the OAuth landing pages with their query and a `station`); the books act, /api and
  the auth and account escape hatches pass. Off with NEXT_PUBLIC_ONBOARDING_BOOKS_GATE_OFF."""
  raise PortStub("src/lib/onboarding/books-gate.ts:decideBooksGate")


async def ensure_sandbox_agent_profile(session: AsyncSession, company_id: UUID) -> None:
  """src/lib/sandbox/ensure-agent.ts ensureSandboxAgentProfile: gives a sandbox company its verified agent_profiles
  row (the demo assistant's identity) when it has none yet."""
  raise PortStub("src/lib/sandbox/ensure-agent.ts:ensureSandboxAgentProfile")


async def guard_sandbox(session: AsyncSession, company_id: UUID) -> Any:
  """src/lib/sandbox/guard.ts guardSandbox: the 403 sandbox_blocked response (bilingual error, error_en,
  sandbox_blocked: true) when company_settings.is_sandbox is true for the company, else None."""
  raise PortStub("src/lib/sandbox/guard.ts:guardSandbox")


def sandbox_blocked_response() -> Any:
  """src/lib/sandbox/guard.ts sandboxBlockedResponse: the 403 guard_sandbox answers, for a door that already knows the
  caller is a sandbox session."""
  raise PortStub("src/lib/sandbox/guard.ts:sandboxBlockedResponse")


async def load_connected_ai_clients(session: AsyncSession, user_id: UUID | str) -> list[str]:
  """src/lib/onboarding/ai-clients.server.ts loadConnectedAiClients: which of 'claude' / 'chatgpt' / 'grok' the user
  has connected over MCP (verified clients of loadAiConnection; api_keys follow the person, read across companies).
  Never raises. Stub (PLAN 4.10), needed by purchasing.api.01 (GET /receipt-hunt/agent-handoff)."""
  raise PortStub("src/lib/onboarding/ai-clients.server.ts:loadConnectedAiClients")


async def is_sandbox_company(session: AsyncSession, company_id: UUID) -> bool:
  """src/lib/sandbox/guard.ts isSandboxCompany: company_settings.is_sandbox is true for the company (a missing row or
  a failed read is false)."""
  raise PortStub("src/lib/sandbox/guard.ts:isSandboxCompany")


def resolve_sandbox_salary_periods(today: Any) -> dict[str, Any]:
  raise PortStub("src/app/api/sandbox/seed/salary.ts:resolveSandboxSalaryPeriods")


def build_sandbox_vat_deadline(today: Any) -> dict[str, Any]:
  raise PortStub("src/app/api/sandbox/seed/vat-deadline.ts:buildSandboxVatDeadline")


# src/lib/onboarding/checklist.ts SKIPPABLE_SETUP_STEPS: the Kom igång steps a person may skip (ui_state.setup_skipped,
# validated by POST /user/ui-state). A value stub (RULINGS 1) until onboarding ports checklist.ts.
type SkippableSetupStep = Literal["skatteverket", "receipts", "claude"]
SKIPPABLE_SETUP_STEPS: tuple[SkippableSetupStep, ...] = ("skatteverket", "receipts", "claude")


def closable_imported_years(periods: list[dict[str, Any]], today_iso: str) -> list[dict[str, Any]]:
  """The imported years that may be klarmarkerade: every year but the latest that has ended and is not closed,
  klarmarkerad or locked."""
  raise PortStub("src/lib/onboarding/closable-imported-years.ts:closableImportedYears")
