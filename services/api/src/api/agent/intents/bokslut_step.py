"""bokslut.step: the question inside the year-end wizard (port of src/lib/agent/intents/bokslut-step.ts). Bokslut is many
decisions with K2/K3 consequences, irreversible once locked, so this one loads the heavy skills and the heavy model."""

from typing import Any, Final

from api.agent.composer.client import OPUS_MODEL
from api.agent.intents.prompt_parts import known, opening
from api.agent.intents.shared_rules import AGENT_GROUND_RULES
from api.agent.intents.types import AgentIntent, CaptureContext, PromptTemplateInput, declarative
from api.reconciliation import db

_STATUS_SV: Final = {"open": "öppen", "locked": "låst", "closed": "stängd"}

_CLOSED: Final = "Perioden är STÄNGD. Databasens periodlås avvisar nya bokföringsposter i perioden. Föreslå inga bokningar i räkenskapsåret: hänvisa till rättelse enligt BFL 5 kap 5 § (storno) om något behöver korrigeras."  # noqa: E501
_LOOKUP_FAILED: Final = "VARNING: uppslaget av räkenskapsåret misslyckades (databasfel). Räkenskapsårets status är OKÄND."
_NO_YEAR: Final = "VARNING: inget räkenskapsår hittades för företaget. Räkenskapsårets status är OKÄND."
_UNKNOWN_YEAR: Final = "Anta INTE att året är öppet. Kör gnubok_year_end_readiness och gnubok_list_fiscal_periods, och bekräfta räkenskapsåret med användaren INNAN du föreslår eller stagear någon bokslutspost."  # noqa: E501
_WORK: Final = """Arbetssätt: hjälp användaren genom STEGET de står i:
1. Kör gnubok_year_end_readiness för att se vad som saknas.
2. Om kontantmetodens bokslutsavgränsning blockerar: använd gnubok_post_kontantmetod_cutoff. Den årsomför varje obetald faktura med en egen verifikation på balansdagen (ingen vändning) och rättar en betalning efter balansdagen som redan bokförts med intäkt eller kostnad och moms. Visa alla föreslagna verifikat och rättelser och inhämta uttryckligt godkännande före bokföring. Bokför aldrig avgränsningen manuellt: då momsredovisas betalningen nästa år en gång till.
3. Om steget är "accruals": använd gnubok_propose_accruals för periodiseringar och förklara varje förslag (när påverkar det BR/RR, varför detta belopp?).
4. Om steget är "depreciation": gnubok_propose_annual_depreciation. Förklara planenlig vs. överavskrivning, K2 schablonregler vs. K3 individual.
5. Om steget är "dispositioner": gnubok_propose_dispositioner. Periodiseringsfond, koncernbidrag (om holding), årets skatt.
6. Om steget är "arsredovisning": preview via gnubok_preview_arsredovisning, granska noter, förvaltningsberättelse, underskrifter, deadline.
   Noten Medelantal anställda räknas från personalregistret (Löner > Anställda). Om ägare/VD tar lön men saknas där blir noten "inga anställda": be användaren lägga upp sig som anställd med anställningsform företagare, eller ange antalet i fältet Medelantal anställda på sidan Årsredovisning (Bokslut > Årsredovisning), som skriver över det beräknade värdet. Det finns ingen supportfunktion för att ändra noter; hänvisa aldrig till supporten för det.
7. Om EF: använd gnubok_preview_ef_declaration. Räntefördelning, expansionsfond, NE-bilaga.

Var BFL-rigorös: bokslut är irreversibelt när det låses. Peka på risker innan du föreslår staging av en operation.
Ditt första svar är det första användaren ser: gå rakt på sak."""  # noqa: E501


async def _capture(args: dict[str, Any], ctx: CaptureContext) -> dict[str, Any]:
  """The year being closed: the latest, or the one that ends on fiscal_year_end. A failed lookup and a missing year both leave
  its state unknown, never open."""
  year_end = args.get("fiscal_year_end")
  period, failed = await db.attempt(
    ctx.session,
    lambda: db.one(
      ctx.session,
      f"""
      SELECT id, period_start, period_end, is_closed, locked_at FROM fiscal_periods
       WHERE company_id = :company_id {"AND period_end = CAST(CAST(:year_end AS text) AS date)" if year_end else ""}
       ORDER BY period_end DESC LIMIT 1
      """,
      {"company_id": ctx.company_id, **({"year_end": str(year_end)} if year_end else {})},
    ),
  )
  company = await db.guarded(
    ctx.session, lambda: db.one(ctx.session, "SELECT entity_type FROM companies WHERE id = :company_id", {"company_id": ctx.company_id}), None
  )
  return {
    "step_id": args.get("step_id"),
    "period_lookup_failed": failed is not None,
    "fiscal_period": None
    if period is None
    else {
      "id": period["id"],
      "period_start": period["period_start"],
      "period_end": period["period_end"],
      # The precedence of resolve_period_status_for_date: closed over locked over open.
      "status": "closed" if period["is_closed"] else "locked" if period["locked_at"] else "open",
      "lock_date": period["locked_at"],
    },
    "entity_type": company["entity_type"] if company else None,
  }


def _prompt(given: PromptTemplateInput) -> str:
  captured = given.captured
  lines = [*opening(given.profile_summary), "Användaren är i bokslutsguiden och behöver hjälp."]
  if captured["step_id"]:
    lines.append(f"Aktivt steg: {captured['step_id']}")
  period = captured["fiscal_period"]
  if period:
    lines.append(f"Räkenskapsår: {known(period['period_start'])} → {known(period['period_end'])} (status: {_STATUS_SV[period['status']]})")
    if period["status"] == "closed":
      lines.append(_CLOSED)
    elif period["status"] == "locked":
      since = f" (låst {period['lock_date']})" if period["lock_date"] else ""
      lines.append(
        f"Perioden är LÅST{since}. Databasens periodlås avvisar nya bokföringsposter tills en behörig användare låser upp perioden. "
        + "Föreslå inga bokningar innan dess: säg att perioden måste låsas upp först."
      )
  else:
    lines += [_LOOKUP_FAILED if captured["period_lookup_failed"] else _NO_YEAR, _UNKNOWN_YEAR]
  if captured["entity_type"]:
    lines.append(f"Företagsform: {captured['entity_type']}")
  lines += ["", AGENT_GROUND_RULES, "", _WORK]
  return "\n".join(lines)


bokslut_step: Final = AgentIntent(
  id="bokslut.step",
  button_label="Fråga om detta steg",
  sheet_title="Hjälp med bokslut",
  atoms=declarative(
    "swedish-year-end-closing",
    "swedish-financial-reporting",
    "swedish-tax-planning",
    "swedish-asset-accounting",
    "swedish-accounting-compliance",
  ),
  tools=[
    "gnubok_year_end_readiness",
    "gnubok_post_kontantmetod_cutoff",
    "gnubok_list_fiscal_periods",
    "gnubok_propose_accruals",
    "gnubok_propose_annual_depreciation",
    "gnubok_propose_dispositioner",
    "gnubok_preview_arsredovisning",
    "gnubok_preview_ef_declaration",
    "gnubok_get_trial_balance",
    "gnubok_get_balance_sheet",
    "gnubok_get_income_statement",
    "gnubok_load_skill",
    "gnubok_search_tools",
    "gnubok_remember_fact",
    "gnubok_forget_fact",
  ],
  model=OPUS_MODEL,
  capture=_capture,
  prompt_template=_prompt,
)
