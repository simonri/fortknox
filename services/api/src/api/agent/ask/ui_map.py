"""src/lib/agent/ask/ui-map.ts: the app's real menu and the page the user is on, as prompt text. A behaving stub (PLAN 4.10)
until agent.api.16: '' is what the TS answers when no map could be built, and the system prompt then has the model say it does
not know where something is."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.ask.errors import Locale


async def build_ui_grounding(session: AsyncSession, company_id: UUID, *, route: str | None = None, locale: Locale | None = None) -> str:
  """buildUiGrounding: best-effort, never raises."""
  return ""


async def ui_label_glossary() -> list[str]:
  """uiLabelGlossary: the app's labels as "Swedish = English" lines, for the chats of a user who runs it in English. None until it
  is ported, and then the chat names pages and buttons in Swedish."""
  return []
