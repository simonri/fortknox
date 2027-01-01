"""src/lib/agent/chat/run-turn.ts: the streaming chat loop. `run_chat_turn` is a stub (PLAN 4.10) until agent.api.04; the
sentence for a failed model call is ported."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.ask.errors import Locale
from api.agent.intents.registry import AgentIntent
from api.common.port_stub import PortStub


def _status_of(err: BaseException | None) -> float | None:
  for name in ("status", "status_code"):
    status = getattr(err, name, None)
    if isinstance(status, int | float) and not isinstance(status, bool):
      return status
  return None


def is_provider_overload(err: BaseException | None) -> bool:
  """The model provider itself is overloaded (529) or unavailable (503)."""
  status = _status_of(err)
  if status is not None:
    return status in (529, 503)
  return "overloaded" in str(err or "").lower()


def friendly_model_error(err: BaseException | None) -> str:
  """A model or transport error as a short Swedish sentence: the chat shows it verbatim, and the SDK's own are English and
  technical."""
  status = _status_of(err)
  words = f"{type(err).__name__} {err or ''}".lower()
  if is_provider_overload(err):
    return "Assistenten är överbelastad just nu, försök igen om en minut."
  if status == 429 or any(part in words for part in ("throttl", "too many", "rate limit", "rate exceeded")):
    return "Anna är upptagen just nu. Vänta en liten stund och försök igen."
  if any(part in words for part in ("timeout", "timed out", "etimedout", "econnreset", "network", "socket")):
    return "Anslutningen till assistenten bröts. Försök igen."
  if status is not None and status >= 500:
    return "Assistenttjänsten har ett tillfälligt fel. Försök igen om en stund."
  return "Något gick fel hos assistenten. Försök igen om en stund."


@dataclass(frozen=True, slots=True)
class ChatTurn:
  """runChatTurn's RunTurnArgs."""

  user_id: UUID
  company_id: UUID
  company_name: str
  first_name: str | None
  intent: AgentIntent
  conversation_id: str
  user_message: str
  # A message the user did not type (the intent's prompt template, a rejection correction): stored for the model, never shown
  # as the user's.
  user_message_hidden: bool
  # The user's UI locale: the agent answers in it.
  locale: Locale
  # A member who may only read (viewer) gets the intent's read tools only.
  read_only: bool
  role: str
  # A StreamEvent to the caller; False when the stream was cancelled.
  emit: Callable[[dict[str, Any]], bool]
  persist: bool = True
  # The profile summary when the caller already read it for this turn; `profile_summary_loaded` tells a None that was read
  # from one that was not.
  preloaded_profile_summary: str | None = None
  profile_summary_loaded: bool = False


async def run_chat_turn(session: AsyncSession, turn: ChatTurn) -> None:
  """runChatTurn: one turn of the chat, streamed through `turn.emit` and persisted. Emits a friendly error before it raises."""
  raise PortStub("src/lib/agent/chat/run-turn.ts:runChatTurn")
