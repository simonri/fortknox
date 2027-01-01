"""The workflow skills the server ships (port of src/lib/agent-skills/workflows/**): each body is a Markdown file beside this
module, with what other code defines filled in as `{{name}}`.

A body is text an AI reads: the tool names in it are wire identifiers, the product's name is Fortknox.
"""

from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Final, Literal

from api.agent.context.wiki_views import MEMORY_PLACE_IN_APP
from api.agent.skills.types import Skill, SkillApplicability
from api.companies.entity_type import ENTITY_TYPE_LABELS_SV, ENTITY_TYPES, creatable_entity_types, is_entity_type_creatable, planned_legal_forms

type AiClient = Literal["claude", "chatgpt", "grok"]
type KvittojaktenHarness = Literal["claude", "chatgpt", "grok", "local"]

_HERE: Final = Path(__file__).parent


@cache
def _text(name: str) -> str:
  return (_HERE / f"{name}.md").read_text(encoding="utf-8")


def _filled(name: str, values: Mapping[str, str]) -> str:
  text = _text(name)
  for key, value in values.items():
    text = text.replace(f"{{{{{key}}}}}", value)
  return text


def _supported_forms() -> str:
  """The legal forms the agent may create, read from the registry, and the planned ones by name, so the agent stops instead of
  registering the nearest supported form."""
  creatable = ", ".join(f"`{form}` ({ENTITY_TYPE_LABELS_SV[form]})" for form in creatable_entity_types())
  not_yet = ", ".join(
    [*(ENTITY_TYPE_LABELS_SV[form] for form in ENTITY_TYPES if not is_entity_type_creatable(form)), *(planned.label for planned in planned_legal_forms())]
  )
  return (
    f"Forms that can be created today: {creatable}. "
    + f"Not yet: {not_yet}. When the registry or the user names one of those, say the form is not "
    + "supported yet and stop; never register it as another form (wrong equity chart)."
  )


def _workflow(slug: str, name: str, summary: str, tags: list[str], *, applicability: SkillApplicability | None = None, **values: str) -> Skill:
  skill: Skill = {"slug": slug, "name": name, "summary": summary, "tags": tags, "body": _filled(slug, values), "tier": "workflow"}
  if applicability is not None:
    skill["applicability"] = applicability
  return skill


def _analysis(slug: str, name: str, summary: str, tags: list[str]) -> Skill:
  return {
    "slug": slug,
    "name": name,
    "summary": summary,
    "tags": tags,
    "body": _filled(f"analyses/{slug}", {"dashboard_rules": DASHBOARD_RULES}),
    "tier": "workflow",
    "source": "accounted",
    "itemKind": "analysis",
    "version": 1,
  }


# ── analyses.ts ──────────────────────────────────────────────────────────────────────────────────────────────────

# How every analysis is built, and that it changes nothing. get_task appends it to an own analysis that does not carry it.
DASHBOARD_RULES: Final = _text("analyses/dashboard-rules").removesuffix("\n")

# Three examples of what an analysis is: an overview, a forecast, a list to act on. Each asks for a dashboard with charts drawn
# as plain SVG: generated charts that loaded a charting library drew empty or wrong.
analysis_skills: Final[list[Skill]] = [
  _analysis(
    "analys-manadsoversikt",
    "Månadsöversikt",
    "Intäkter, kostnader och resultat månad för månad, med nyckeltal mot året innan, som en dashboard.",
    ["analysis", "dashboard", "resultat"],
  ),
  _analysis(
    "analys-kassaprognos",
    "Kassaprognos 30 dagar",
    "Saldot på företagskontot dag för dag de kommande 30 dagarna, med en varning om det blir för lite.",
    ["analysis", "dashboard", "likviditet"],
  ),
  _analysis(
    "analys-kostnadskoll",
    "Kostnadskoll",
    "Prenumerationer och återkommande kostnader: vad de kostar per år, vad som ökat och vad som är värt att se över.",
    ["analysis", "dashboard", "kostnader"],
  ),
]


# ── index.ts ─────────────────────────────────────────────────────────────────────────────────────────────────────

workflow_skills: Final[list[Skill]] = [
  _workflow(
    "bookkeep",
    "Bokför transaktioner",
    "Book bank transactions: suggest, categorize or match, use existing underlag, handle private, representation, reverse charge and duplicates, "
    + "stage for approval.",
    ["bookkeeping", "transactions", "daily", "categorize", "underlag"],
  ),
  _workflow(
    "month-end-close",
    "Month-End Close (Månadsavslut)",
    "Close a month: everything booked with underlag, accounts reconciled, voucher gaps explained, monthly VAT ready, then the user sets the lock date.",
    ["monthly", "close", "reconciliation", "vat", "lock", "voucher-gaps"],
    applicability={"entity_type": "both"},
  ),
  _workflow(
    "quarterly-vat-review",
    "Momsdeklaration",
    "Review and file the momsdeklaration for a monthly, quarterly or annual period: cadence, readiness, ruta-by-ruta review, reverse charge, "
    + "momsredovisning, validation, BankID filing, payment.",
    ["vat", "moms", "momsdeklaration", "monthly", "quarterly", "yearly", "compliance", "skatteverket"],
    applicability={"entity_type": "both", "requires": ["vat_registered"]},
  ),
  _workflow(
    "year-end-close",
    "Year-End Close (Årsbokslut)",
    "AB årsbokslut: clear readiness blockers, book periodiseringar, avskrivningar and the owner's dispositioner, then gnubok_run_year_end on the "
    + "OPEN period after an explicit yes. Irreversible.",
    ["yearly", "close", "bokslut", "arsbokslut", "arsredovisning", "dispositioner", "compliance"],
    applicability={"entity_type": "AB"},
  ),
  _workflow(
    "invoicing-rules",
    "Fakturera rätt",
    "Invoice or quote end to end: what to ask, VAT and VIES, ROT/RUT, drafts, send, kontant vs faktureringsmetoden, Peppol (gated per company).",
    ["invoicing", "vat", "compliance", "eu", "rot-rut", "quotes"],
    applicability={"entity_type": "both"},
  ),
  _workflow(
    "payroll-monthly",
    "Lön och AGI",
    "Monthly salary run and AGI: check employees and legal form, register absence and changes, calculate, review, book, then generate or file the "
    + "AGI before the deadline.",
    ["monthly", "payroll", "lön", "agi", "arbetsgivardeklaration", "compliance"],
    applicability={"entity_type": "both", "requires": ["employees"]},
  ),
  _workflow(
    "bank-reconciliation",
    "Bank Reconciliation",
    "Stämma av banken: pick the right match/link tool, categorize PSD2 rows, handle kontant- vs faktureringsmetoden, resolve duplicates, verify "
    + "with ledger reports.",
    ["monthly", "reconciliation", "bank", "verification", "matching"],
    applicability={"entity_type": "both"},
  ),
  _workflow(
    "kreditfaktura-process",
    "Kreditfaktura",
    "Fix a wrong invoice legally: edit a draft, kreditfaktura plus reissue, refund and bank row, supplier credit notes, or rättelse when only the "
    + "booking is wrong.",
    ["invoicing", "kreditfaktura", "credit-note", "refund", "rattelse", "vat", "compliance"],
    applicability={"entity_type": "both"},
  ),
  _workflow(
    "customer-onboarding",
    "Customer Onboarding",
    "Decision tree for customer_type (individual/swedish_business/eu_business/non_eu_business), VIES validation, ROT/RUT setup.",
    ["onboarding", "customer", "vat", "eu", "rot-rut"],
    applicability={"entity_type": "both"},
  ),
  _workflow(
    "reconcile-month",
    "Stäm av månaden",
    "Stäm av månaden per konto: explain every difference on bank, skattekonto and other balance accounts, then stage an \"avstämt t.o.m.\" sign-off "
    + "per account.",
    ["monthly", "reconciliation", "bank", "skattekonto", "sign-off", "avstämning"],
    applicability={"entity_type": "both"},
  ),
  _workflow(
    "onboarding",
    "Onboarding: New Company Setup",
    "Set up a company in chat: orgnr + previous system first, prefill via gnubok_lookup_company, one confirm to create, SIE history via preflight + "
    + "staged import, then bank/Skatteverket cards.",
    ["onboarding", "setup", "company", "bank", "skatteverket", "sie", "migration", "agent-first"],
    supported_forms=_supported_forms(),
  ),
  _workflow(
    "start-company",
    "Start an Aktiebolag",
    "Start a new aktiebolag from the chat: interview the founder one decision at a time, make the documents, guide bank and verksamt.se, then set "
    + "the company up in Fortknox after registration.",
    ["formation", "starta bolag", "aktiebolag", "bolagsbildning", "verksamt", "agent-first"],
  ),
  _workflow(
    "tax-planning",
    "Skatteplanering",
    "Before year-end: estimate the owner's tax options (periodiseringsfond, överavskrivningar, lön vs utdelning, EF egenavgifter and "
    + "räntefördelning). Read-only; the owner decides.",
    ["yearly", "tax", "skatteplanering", "periodiseringsfond", "3:12", "planning"],
    applicability={"entity_type": "both"},
  ),
  _workflow(
    "create-skill",
    "Skapa instruktion",
    "Turn what the user describes into their own workflow, knowledge or analysis: a few follow-up questions, a summary to confirm, then save it "
    + "with gnubok_create_skill.",
    ["skills", "own-skill", "create"],
  ),
  _workflow(
    "company-facts-import",
    "Company Facts Import",
    "Tell Fortknox what you already remember about the business: list it, show the user, save what they confirm with gnubok_remember_fact (origin "
    + "onboarding_import).",
    ["onboarding", "memory", "facts", "company", "agent-first"],
    memory_place=MEMORY_PLACE_IN_APP,
  ),
  # The product's own analyses: loadable like any skill, listed under Analyser.
  *analysis_skills,
]


# ── kvittojakten.ts ──────────────────────────────────────────────────────────────────────────────────────────────

_HARNESS_NAMES: Final[dict[KvittojaktenHarness, str]] = {"local": "local agents", "claude": "Claude", "chatgpt": "ChatGPT", "grok": "Grok"}


def kvittojakten_slug(harness: KvittojaktenHarness) -> str:
  """ "kvittojakten" for a local agent, "kvittojakten-<client>" for the three chat clients."""
  return "kvittojakten" if harness == "local" else f"kvittojakten-{harness}"


def _part(name: str, values: Mapping[str, str] | None = None) -> str:
  return _filled(f"kvittojakten/{name}", values or {}).removesuffix("\n")


def build_kvittojakten_skill(harness: KvittojaktenHarness) -> Skill:
  """Finding missing underlag in the user's own mailbox. The product's side is the same for every harness; how one reads mail,
  moves a file and shows the approval is a block of its own, and each harness gets its own slug so the app can name it. Claude
  and local agents also get the portal and Photos sections: they can drive a browser and a shell."""
  sections = {}
  if harness in ("claude", "local"):
    sections = {"portal": _part("portal", {"bring_in": _part(f"portal-{harness}")}), "photos": _part("photos")}
  return {
    "slug": kvittojakten_slug(harness),
    "name": f"Kvittojakten ({_HARNESS_NAMES[harness]})",
    "summary": "Find missing underlag in the user's own mailbox, bring them into Fortknox and stage the links for approval. "
    + f"Instructions for {_HARNESS_NAMES[harness]}.",
    "tags": ["kvitto", "underlag", "documents", "mail", "receipt-hunt"],
    "tier": "workflow",
    "body": f"# Kvittojakten: Fortknox\n\n{_part('shared')}\n\n{_part(f'harness-{harness}', sections)}\n",
  }


kvittojakten_skills: Final[list[Skill]] = [build_kvittojakten_skill(harness) for harness in _HARNESS_NAMES]
