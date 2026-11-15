"""Per-user rate limiter for the in-app AI agent's LLM endpoints (port of lib/rate-limits/agent.ts).

Backed by the `check_and_increment_agent_quota` RPC, which the agent module ports (a stub until then). The limits
are deliberately GENEROUS: a heavy user (dozens of turns a day) never hits them; the cap only bounds runaway model
spend from a loop-firing session or reload-spammed onboarding. Keyed per user.
"""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service as agent_service
from api.common.port_stub import PortStub
from api.logging import Logger

log: Logger = structlog.get_logger("agent-rate-limit")

MINUTE_MAX = 30
DAY_MAX = 1000


@dataclass(frozen=True, slots=True)
class AgentLimitResult:
  ok: bool
  retry_after_sec: int | None = None
  scope: Literal["minute", "day"] | None = None


async def check_agent_rate_limit(session: AsyncSession, user_id: UUID | str) -> AgentLimitResult:
  try:
    data = await agent_service.check_and_increment_agent_quota(session, user_id, MINUTE_MAX, DAY_MAX)
  except PortStub:
    raise
  except Exception as error:
    # Fail open on infra error: the limiter is defense in depth; better to serve a real user than to 429 them
    # because the RPC blipped.
    log.error(  # noqa: TRY400 - the TS console.error, no traceback
      "[agent-rate-limit] RPC failed:", error=repr(error)
    )
    return AgentLimitResult(ok=True)
  result = data or {"ok": True}
  return AgentLimitResult(ok=result["ok"], scope=result.get("scope"), retry_after_sec=result.get("retry_after_sec"))


def agent_rate_limit_response_body(result: AgentLimitResult) -> dict[str, str]:
  """The 429 body for a rate-limited agent request. The chat client shows `error` verbatim: a friendly Swedish
  sentence."""
  if result.scope == "day":
    return {"error": "Du har nått dagens gräns för förfrågningar till assistenten. Försök igen senare."}
  return {"error": "För många förfrågningar till assistenten just nu. Vänta en stund och försök igen."}
