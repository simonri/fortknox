"""What Hem reads from onboarding (onboarding.api.02/03). Stubs (PLAN 4.10) for workspace.web.01/02 (api.workspace.hem);
the pure rules Hem needs meanwhile behave as the TS body does, the rest raises until onboarding ports it."""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypedDict
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

log = structlog.get_logger("ai-clients")

type HemGateDecision = Literal["render", "onboarding", "byra"]


def decide_hem_gate(*, onboarding_complete: bool | None, company_picked: bool, is_byra_member: bool) -> HemGateDecision:
  """src/lib/onboarding/hem-gate.ts decideHemGate: a company that never finished onboarding (a missing settings row
  reads as that) goes to the journey, except for a byrå member who did not pick it this session, who goes to the
  cockpit: the journey is a dead end for them. Behaving stub, the TS body."""
  if onboarding_complete:
    return "render"
  if not company_picked and is_byra_member:
    return "byra"
  return "onboarding"


def has_bank_feed(*, active_bank_connections: int, transaction_count: int) -> bool:
  """src/lib/onboarding/checklist.ts hasBankFeed: whether bank rows can reach the company. Behaving stub, the TS body."""
  return active_bank_connections > 0 or transaction_count > 0


# src/lib/onboarding/checklist.ts RECEIPT_UPLOAD_SOURCES: upload sources that mean a person put an underlag into the
# company. 'api' is a provider migration's old documents and 'system' is generated (value stub, RULINGS 1).
RECEIPT_UPLOAD_SOURCES: tuple[str, ...] = ("camera", "file_upload", "scan", "email", "whatsapp", "mail_hunt", "e_invoice")

# src/lib/onboarding/checklist.ts SKIPPABLE_SETUP_STEPS (value stub, RULINGS 1).
SKIPPABLE_SETUP_STEPS: tuple[str, ...] = ("skatteverket", "receipts", "claude")


def skipped_setup_steps(ui_state: Any, company_id: UUID | str) -> list[str]:
  """src/lib/onboarding/checklist.ts skippedSetupSteps: the steps this user skipped for the company
  (ui_state.setup_skipped), unknown ids dropped. Behaving stub, the TS body."""
  skipped = ui_state.get("setup_skipped") if isinstance(ui_state, Mapping) else None
  stored = skipped.get(str(company_id)) if isinstance(skipped, Mapping) else None
  return [step for step in SKIPPABLE_SETUP_STEPS if step in stored] if isinstance(stored, list) else []


class AiConnection(TypedDict):
  """src/lib/onboarding/ai-clients.ts AiConnection."""

  connected: bool
  clients: list[str]


async def read_ai_connection(session: AsyncSession, user_id: UUID | str) -> AiConnection:
  """src/lib/onboarding/ai-clients.server.ts readAiConnection: whether the person has an agent connected (a live OAuth
  MCP key, whatever company it is bound to) and which of Claude, ChatGPT and Grok it is when known. Raises on a failed
  read: guessing "not connected" would re-open the connect step for a connected user."""
  raise PortStub("src/lib/onboarding/ai-clients.server.ts:readAiConnection")


async def load_ai_connection(session: AsyncSession, user_id: UUID | str) -> AiConnection:
  """src/lib/onboarding/ai-clients.server.ts loadAiConnection: the connection where the readout only decorates a page or a
  button. A failed read answers no connection rather than raising, and is logged."""
  try:
    async with session.begin_nested():
      return await read_ai_connection(session, user_id)
  except PortStub:
    raise
  except Exception as error:
    log.warning("connected AI clients read failed, answering none", userId=str(user_id), error=repr(error))
    return {"connected": False, "clients": []}


async def read_first_task_client(session: AsyncSession, user_id: UUID | str, connection: AiConnection) -> str | None:
  """src/lib/onboarding/ai-clients.server.ts readFirstTaskClient: the client Hem asks for a first task; reads nothing
  without a client to name."""
  raise PortStub("src/lib/onboarding/ai-clients.server.ts:readFirstTaskClient")


def is_hem_first_thing_enabled(user_id: UUID | str | None) -> bool:
  """src/lib/onboarding/first-thing-rollout.ts isHemFirstThingEnabled: whether this person's Hem may open on the
  first-thing block (HEM_FIRST_THING_USER_IDS)."""
  raise PortStub("src/lib/onboarding/first-thing-rollout.ts:isHemFirstThingEnabled")


def hem_first_thing_created_from() -> str | None:
  """src/lib/onboarding/first-thing-rollout.ts hemFirstThingCreatedFrom: the first day (YYYY-MM-DD) a company may have
  been created on to get the block (HEM_FIRST_THING_FROM), or None."""
  raise PortStub("src/lib/onboarding/first-thing-rollout.ts:hemFirstThingCreatedFrom")


async def load_ai_clients_bound_to(session: AsyncSession, user_id: UUID | str, company_id: UUID | str) -> list[str]:
  """src/lib/onboarding/ai-clients.server.ts loadAiClientsBoundTo: the person's AI clients whose connection starts in
  this company when a hand-off names none. Never raises: a failed read answers none."""
  raise PortStub("src/lib/onboarding/ai-clients.server.ts:loadAiClientsBoundTo")


_FIRST_THING = "src/lib/onboarding/first-thing.ts"


def is_new_company(created_at: str | None, today: str) -> bool:
  """isNewCompany: whether the company is young enough (FIRST_THING_MAX_COMPANY_AGE_DAYS) to open Hem on one first
  thing. An unreadable date answers False."""
  raise PortStub(f"{_FIRST_THING}:isNewCompany")


def created_on_or_after(created_at: str | None, first_day: str) -> bool:
  """createdOnOrAfter: by the UTC day of the creation time. An unreadable date answers False."""
  raise PortStub(f"{_FIRST_THING}:createdOnOrAfter")


class FirstThing(TypedDict):
  """FirstThing: `kind` and `lead` as the web's lib/onboarding/first-thing.ts, `after` its AiTask rows."""

  kind: str
  lead: str
  after: list[dict[str, Any]]


def pick_first_thing(
  *,
  in_rollout: bool,
  counts: Mapping[str, int],
  has_bank_feed: bool,
  has_imported_books: bool,
  has_transactions: bool,
  company_created_at: str | None,
  today: str,
  closed: bool,
  can_write: bool,
  demo_company: bool,
  bank_connect_offered: bool,
  created_from: str | None,
) -> FirstThing | None:
  """pickFirstThing: the one first thing Hem opens on, or None for Hem as usual."""
  raise PortStub(f"{_FIRST_THING}:pickFirstThing")


# src/lib/onboarding/question-first.ts ANSWER_PICKUP_WINDOW_MS (value stub, RULINGS 1).
ANSWER_PICKUP_WINDOW_MS = 15 * 60 * 1000


def walk_questions(questions: Sequence[Mapping[str, Any]], passed_at: str | None) -> list[dict[str, Any]]:
  """src/lib/onboarding/question-first.ts walkQuestions: the open questions filed after the time the person last went
  through the walk, as WalkQuestion {question_id, question, why, options}."""
  raise PortStub("src/lib/onboarding/question-first.ts:walkQuestions")
