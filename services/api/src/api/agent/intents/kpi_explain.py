"""kpi.explain: what drives a nyckeltal and whether it is healthy (port of src/lib/agent/intents/kpi-explain.ts). Only the number
the user looked at is captured; the agent reads the rest."""

from typing import Any, Final

from api.agent.composer.client import SONNET_MODEL
from api.agent.intents.prompt_parts import opening, sv
from api.agent.intents.types import AgentIntent, CaptureContext, PromptTemplateInput, declarative
from api.common.js_error import UNDEFINED, js_str

_WORK: Final = """Arbetssätt:
1. Förklara KORT vad nyckeltalet mäter och hur det räknas ut (formel + ingående konton).
2. Hämta gnubok_get_kpi_report / gnubok_get_income_statement för att se vad som driver siffran just nu.
3. Peka på vad användaren kan göra om siffran är låg eller hög: utan att moralisera.
4. Om det är ovanligt för deras bransch eller jämförelseperiod, säg det.

Svara med max 4-5 korta stycken. Ditt första svar är det första användaren ser."""


async def _capture(args: dict[str, Any], _ctx: CaptureContext) -> dict[str, Any]:
  return {"kpi_key": args.get("kpi_key", UNDEFINED), **{key: args.get(key) for key in ("value", "period_label", "trend")}}


def _prompt(given: PromptTemplateInput) -> str:
  captured = given.captured
  lines = [*opening(given.profile_summary), f'Användaren tittar på nyckeltalet "{js_str(captured["kpi_key"])}".']
  if captured["value"] is not None:
    lines.append(f"Visat värde: {sv(captured['value'])}")
  if captured["period_label"]:
    lines.append(f"Period: {captured['period_label']}")
  if captured["trend"]:
    lines.append(f"Trend: {captured['trend']}")
  return "\n".join([*lines, "", _WORK])


kpi_explain: Final = AgentIntent(
  id="kpi.explain",
  button_label="Förklara denna siffra",
  sheet_title="Förklara nyckeltalet",
  atoms=declarative("swedish-financial-reporting", modifiers=False),
  tools=[
    "gnubok_get_kpi_report",
    "gnubok_get_income_statement",
    "gnubok_get_balance_sheet",
    "gnubok_get_general_ledger",
    "gnubok_query_journal",
    "gnubok_load_skill",
    "gnubok_search_tools",
    "gnubok_remember_fact",
    "gnubok_forget_fact",
  ],
  model=SONNET_MODEL,
  capture=_capture,
  prompt_template=_prompt,
)
