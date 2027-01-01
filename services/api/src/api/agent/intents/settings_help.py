"""settings.help: what the choices of a settings panel affect (port of src/lib/agent/intents/settings-help.ts)."""

from typing import Any, Final

from api.agent.composer.client import SONNET_MODEL
from api.agent.intents.prompt_parts import opening
from api.agent.intents.types import PROGRESSIVE, AgentIntent, CaptureContext, PromptTemplateInput

_WORK: Final = "Vänta in användarens fråga. Om de inte säger något, börja med en kort sammanfattning av panelens syfte. Var direkt."


async def _capture(args: dict[str, Any], _ctx: CaptureContext) -> dict[str, Any]:
  return {"panel": args.get("panel")}


def _prompt(given: PromptTemplateInput) -> str:
  panel = given.captured["panel"]
  asked = f"Användaren är i en inställningspanel{f' ({panel})' if panel else ''} och vill förstå vad valen påverkar."
  return "\n".join([*opening(given.profile_summary), asked, "", _WORK])


settings_help: Final = AgentIntent(
  id="settings.help",
  button_label="Förklara dessa inställningar",
  sheet_title="Hjälp med inställningar",
  atoms=PROGRESSIVE,
  tools=[
    "gnubok_search_tools",
    "gnubok_list_skills",
    "gnubok_load_skill",
    "gnubok_remember_fact",
    "gnubok_forget_fact",
  ],
  model=SONNET_MODEL,
  capture=_capture,
  prompt_template=_prompt,
)
