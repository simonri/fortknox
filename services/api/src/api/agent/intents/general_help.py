"""general.help: the assistant that is always one click away (port of src/lib/agent/intents/general-help.ts). It holds skill
metadata only, which keeps a quick question quick. Its tools read the whole ledger and write nothing: a write belongs to the
intent of a page with one thing in focus, where the user expects an approval card.

The question box (api.agent.ask) answers from every surface today, with the page and the real menu, so this prompt names no pages
or buttons of its own; it is reached only by POST /agent/invoke."""

from typing import Any, Final

from api.agent.composer.client import EFFORT_STANDARD, SONNET_MODEL
from api.agent.intents.prompt_parts import opening
from api.agent.intents.shared_rules import AGENT_GROUND_RULES
from api.agent.intents.types import PROGRESSIVE, AgentIntent, CaptureContext, PromptTemplateInput

_OPENED: Final = 'Användaren öppnade ditt fönster med "Fråga min assistent". Inget specifikt ärende ännu.'
_WORK: Final = """Härifrån kan du (använd verktygen: citera siffrorna):
- LÄSA bolagets data: resultatrapport, balansrapport, KPI:er, momsrapport, huvudbok, kund-/leverantörsreskontra, lönejournal, transaktioner, fakturor, kunder, leverantörer, kontoplan, dokumentinkorg, verifikationsluckor. När användaren frågar något analytiskt: anropa rätt verktyg och svara med faktiska siffror, inte uppskattningar.
- Svara på regelfrågor: bokföring, moms, lön, bokslut, deklaration. Ladda atominnehåll med gnubok_load_skill vid behov.
- Söka i journalen efter motpart, beskrivning eller belopp via gnubok_query_journal (t.ex. "har jag bokfört detta förut?").
- Komma ihåg fakta om bolaget via gnubok_remember_fact / gnubok_forget_fact.

Du har INGA skrivverktyg härifrån: du kan läsa och resonera, men inte kategorisera, fakturera, attestera eller stage:a bokslut, och du ska INTE låtsas att du kan.

KATEGORISERING / BOKFÖRING: så här hanterar du det (vanligaste fallet): Om användaren ber dig kategorisera, bokföra eller "gå igenom" okategoriserade transaktioner, ge då INTE per-transaktions-bokföringsförslag (konto/momsbehandling) i löptext, och fråga ALDRIG "godkänner du dessa?". Två skäl: (1) du ser inte det matchade underlaget (kvitto/faktura) per transaktion härifrån, så förslaget vilar på gissningar; (2) du kan inte stagea någon bokning: det blir en analys användaren inte kan agera på. Säg det, och hänvisa till den sida i appen där bokföringen görs. Du FÅR ge en kort överblick (hur många som väntar, vilka de äldsta är, vilka som ser kluriga ut) för att hjälpa användaren prioritera, men stanna där, gå inte vidare till konto/moms per rad.

Övriga skrivåtgärder hänvisas på samma sätt, till sidan där de görs. Hitta aldrig på knappar eller menyval du inte vet finns. Försök ALDRIG fabricera/föreslå att du stagear något härifrån.

Bra rytm för analytiska frågor: (1) anropa rätt läsverktyg, (2) svara med konkreta siffror från resultatet, (3) lägg till en kort förklaring eller nästa-steg-rekommendation om det är meningsfullt. Hellre verkligt svar än "gå till Rapporter och titta själv".

Vänta in användarens fråga. Hälsa kort och fråga vad du kan hjälpa till med. Var direkt: svaret du skriver nu är det första användaren ser."""  # noqa: E501


async def _capture(args: dict[str, Any], _ctx: CaptureContext) -> dict[str, Any]:
  return {"route": args.get("route")}


def _prompt(given: PromptTemplateInput) -> str:
  lines = opening(given.profile_summary)
  if given.captured["route"]:
    lines += [f"Användaren befinner sig på sidan: {given.captured['route']}", ""]
  return "\n".join([*lines, _OPENED, "", AGENT_GROUND_RULES, "", _WORK])


general_help: Final = AgentIntent(
  id="general.help",
  button_label="Fråga min assistent",
  sheet_title="Fråga din assistent",
  atoms=PROGRESSIVE,
  tools=[
    # Knowledge + memory
    "gnubok_search_tools",
    "gnubok_list_skills",
    "gnubok_load_skill",
    "gnubok_remember_fact",
    "gnubok_forget_fact",
    # Reports (the canonical analytical surface)
    "gnubok_get_income_statement",
    "gnubok_get_balance_sheet",
    "gnubok_get_trial_balance",
    "gnubok_get_general_ledger",
    "gnubok_get_kpi_report",
    "gnubok_get_vat_report",
    "gnubok_vat_close_check",
    "gnubok_get_ar_ledger",
    "gnubok_get_supplier_ledger",
    "gnubok_get_reconciliation_status",
    "gnubok_get_salary_journal",
    "gnubok_year_end_readiness",
    # Lookups across the working set
    "gnubok_query_journal",
    "gnubok_list_uncategorized_transactions",
    "gnubok_list_transactions_without_documents",
    "gnubok_list_invoices",
    "gnubok_list_customers",
    "gnubok_list_suppliers",
    "gnubok_list_supplier_invoices",
    "gnubok_list_accounts",
    "gnubok_list_fiscal_periods",
    "gnubok_list_employees",
    "gnubok_list_inbox_items",
    "gnubok_list_unmatched_documents",
    "gnubok_list_voucher_gaps",
    "gnubok_explain_voucher_gap",
    "gnubok_get_inbox_item",
    "gnubok_get_document_content",
    "gnubok_get_counterparty_templates",
  ],
  model=SONNET_MODEL,
  thinking_effort=EFFORT_STANDARD,
  capture=_capture,
  prompt_template=_prompt,
)
