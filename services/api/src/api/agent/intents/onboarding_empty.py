"""onboarding.empty: how to get started, from a page with nothing on it yet (port of src/lib/agent/intents/onboarding-empty.ts)."""

from typing import Any, Final

from api.agent.composer.client import SONNET_MODEL
from api.agent.intents.prompt_parts import opening
from api.agent.intents.types import PROGRESSIVE, AgentIntent, CaptureContext, PromptTemplateInput

_SUBJECTS: Final = (
  ("/transactions", "transaktioner"),
  ("/customers", "kunder"),
  ("/invoices", "kundfakturor"),
  ("/supplier-invoices", "leverantörsfakturor"),
  ("/bookkeeping", "bokföring"),
  ("/assets", "anläggningstillgångar"),
  ("/reports", "rapporter"),
  ("/salary", "löner"),
)

_WORK: Final = "Förklara kort vad sidan är till för och vilka 1-2 nästa steg som ger mest värde för just denna användare. Var konkret."


async def _capture(args: dict[str, Any], _ctx: CaptureContext) -> dict[str, Any]:
  route, subject = args.get("route"), args.get("subject")
  if subject is None and route:
    subject = next((name for prefix, name in _SUBJECTS if route.startswith(prefix)), None)
  return {"route": route, "subject": subject}


def _prompt(given: PromptTemplateInput) -> str:
  route, subject = given.captured["route"], given.captured["subject"]
  lines = [*opening(given.profile_summary), f"Användaren är på en tom sida{f' för {subject}' if subject else ''} och vill komma igång."]
  if route:
    lines.append(f"Route: {route}")
  return "\n".join([*lines, "", _WORK])


onboarding_empty: Final = AgentIntent(
  id="onboarding.empty",
  button_label="Visa mig hur jag kommer igång",
  sheet_title="Komma igång",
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
