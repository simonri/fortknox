"""vat.review: a sanity check of a momsdeklaration before it is filed (port of src/lib/agent/intents/vat-review.ts). The agent reads
the rutor through its tool; only the period is captured. Without one it is the company's latest: as in Accounted, a monthly company
asked in January gets period 0 of the new year."""

from typing import Any, Final

from api.agent.composer.client import EFFORT_DEEP, OPUS_MODEL
from api.agent.intents.prompt_parts import known, opening
from api.agent.intents.shared_rules import AGENT_GROUND_RULES
from api.agent.intents.types import AgentIntent, CaptureContext, PromptTemplateInput, declarative
from api.common.dates import stockholm_year_month
from api.common.js_error import js_str
from api.reconciliation import db

_WORK: Final = """Arbetssätt:
1. Hämta declarationen med gnubok_get_vat_report (period_type, year, period).
2. Hämta gnubok_vat_close_check för pre-filing varningar (t.ex. ensidig reverse charge utan motpost).
3. Återrapportera Rutor 05-62 i ett kort format användaren kan ögna igenom: SE-försäljning, EU-tjänster, export, ingående/utgående moms per skattesats, reverse-charge-vyer, samt Ruta 49 (att betala / återfå).
4. Varna explicit för anomalier: stora avvikelser mot förra perioden, oväntade reverse-charge-belopp, saknad motpost.
5. Påminn om deadline (deklarationsdatum + betalningsdatum) och rekommendera fortsatta steg om allt ser bra ut.

Svara kort och konkret. Använd tabellform när det hjälper användaren skanna siffrorna. Ditt första svar är det första användaren ser."""  # noqa: E501


def _latest_period(period_type: str, month: int) -> int:
  if period_type == "monthly":
    return month - 1
  if period_type == "quarterly":
    return (month - 1) // 3 or 4
  return 1


async def _capture(args: dict[str, Any], ctx: CaptureContext) -> dict[str, Any]:
  settings = await db.guarded(
    ctx.session, lambda: db.one(ctx.session, "SELECT moms_period FROM company_settings WHERE company_id = :company_id", {"company_id": ctx.company_id}), None
  )
  moms_period = settings["moms_period"] if settings else None
  today = stockholm_year_month()
  period_type, year, period = args.get("period_type"), args.get("year"), args.get("period")
  if period_type is None:
    period_type = moms_period if moms_period in ("yearly", "monthly") else "quarterly"
  if year is None:
    year = today["year"]
  if period is None:
    period = _latest_period(period_type, today["month"])
  if period_type == "yearly":
    label = js_str(year)
  elif period_type == "quarterly":
    label = f"Q{js_str(period)} {js_str(year)}"
  else:
    label = f"{js_str(year)}-{js_str(period).rjust(2, '0')}"
  return {
    "period": {"period_type": period_type, "year": year, "period": period, "label": label},
    "company_moms_period": moms_period,
    "filing_deadline": None,
  }


def _prompt(given: PromptTemplateInput) -> str:
  captured, period = given.captured, given.captured["period"]
  lines = [
    *opening(given.profile_summary),
    "Användaren granskar en momsdeklaration innan inlämning.",
    "",
    AGENT_GROUND_RULES,
    "",
    f"Period: {known(period['label'])} ({known(period['period_type'])})",
  ]
  if captured["company_moms_period"]:
    lines.append(f"Företagets momsperiod: {captured['company_moms_period']}")
  return "\n".join([*lines, "", _WORK])


vat_review: Final = AgentIntent(
  id="vat.review",
  button_label="Fråga om denna deklaration",
  sheet_title="Granska momsdeklaration",
  atoms=declarative("swedish-vat", "swedish-accounting-compliance"),
  tools=[
    "gnubok_get_vat_report",
    "gnubok_vat_close_check",
    "gnubok_query_journal",
    "gnubok_load_skill",
    "gnubok_search_tools",
    "gnubok_remember_fact",
    "gnubok_forget_fact",
  ],
  model=OPUS_MODEL,
  thinking_effort=EFFORT_DEEP,
  capture=_capture,
  prompt_template=_prompt,
)
