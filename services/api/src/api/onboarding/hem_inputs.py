"""What Hem reads from onboarding (onboarding.api.02/03). Stubs (PLAN 4.10) for workspace.web.01 (api.workspace.hem);
the pure rules behave as the TS body does, the reads raise until onboarding ports them."""

from collections.abc import Mapping
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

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


async def read_first_task_client(session: AsyncSession, user_id: UUID | str, connection: AiConnection) -> str | None:
  """src/lib/onboarding/ai-clients.server.ts readFirstTaskClient: the client Hem asks for a first task; reads nothing
  without a client to name."""
  raise PortStub("src/lib/onboarding/ai-clients.server.ts:readFirstTaskClient")


def is_hem_first_thing_enabled(user_id: UUID | str | None) -> bool:
  """src/lib/onboarding/first-thing-rollout.ts isHemFirstThingEnabled: whether this person's Hem may open on the
  first-thing block (HEM_FIRST_THING_USER_IDS)."""
  raise PortStub("src/lib/onboarding/first-thing-rollout.ts:isHemFirstThingEnabled")
