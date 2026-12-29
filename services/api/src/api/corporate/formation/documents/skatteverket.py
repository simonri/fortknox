"""What to answer in Skatteverket's Företagsregistrering (SKV 4620, the e-service "F-skatt, moms, arbetsgivare och SNI-koder" on verksamt.se)
once Bolagsverket has registered the company (port of src/lib/formation/documents/skatteverket.ts).

Sources (Skatteverket's pages, checked 2026-11-19): registration is free and takes up to six weeks; only a signatory registered at
Bolagsverket can use the e-service for the company; without F-skatt, customers buying services withhold tax; VAT registration is required
above 120,000 kr turnover in a calendar year (since 2025-01-01), and regardless of turnover in some EU and reverse-charge cases; VAT periods:
a full year up to 1 MSEK, quarterly up to 40 MSEK, monthly above; an owner who takes salary makes the AB an employer, registered before the
first payment; the preliminary income declaration sets the monthly preliminary tax, and new businesses may ask at registration to defer the
first three months; the fiscal year passes from Bolagsverket automatically; Skatteverket does not choose SNI codes."""

from typing import Final, Literal

from api.corporate.formation.answers import Answers
from api.corporate.formation.document_model import DocBlock, FormationDocument, bold_paragraph, fields, heading, muted_paragraph, paragraph
from api.corporate.formation.documents.context import DocumentContext
from api.corporate.formation.documents.facts import first_fiscal_year, first_fiscal_year_sentence, fiscal_year_short
from api.corporate.formation.documents.format import BLANK, business_sentence, company_name, company_org_number, kr

VAT_THRESHOLD: Final = 120_000
_VAT_YEAR_MAX: Final = 1_000_000
_VAT_QUARTER_MAX: Final = 40_000_000

_VAT_PERIOD_LABEL: Final = {"month": "Månad", "quarter": "Kvartal", "year": "Helår"}
_EMPLOYER: Final = {"now": "Ja, registrera nu", "later": "Ja, registrera innan den första lönen betalas ut", "no": "Inte nu"}

type VatAnswer = Literal["register", "not_required", "unknown"]


def vat_answer(a: Answers) -> VatAnswer:
  turnover = a["tax"]["expectedTurnover"]
  if turnover is None:
    return "unknown"
  return "register" if turnover > VAT_THRESHOLD else "not_required"


_VAT_ANSWER_TEXT: Final[dict[VatAnswer, str]] = {
  "register": "Ja",
  "not_required": "Inte nödvändigt nu. Ni kan registrera er frivilligt.",
  "unknown": BLANK,
}


def _vat_period_note(a: Answers) -> str | None:
  turnover, period = a["tax"]["expectedTurnover"], a["tax"]["vatPeriod"]
  if turnover is None:
    return None
  if turnover > _VAT_QUARTER_MAX and period != "month":
    return "Med en omsättning över 40 miljoner kr redovisas moms varje månad."
  if turnover > _VAT_YEAR_MAX and period == "year":
    return "Helår går bara med en omsättning upp till 1 miljon kr. Välj kvartal eller månad."
  return None


def _kr_or_blank(amount: int | None) -> str:
  return BLANK if amount is None else kr(amount)


def _vat(a: Answers) -> list[DocBlock]:
  vat, note = vat_answer(a), _vat_period_note(a)
  return [
    heading("Moms"),
    fields(
      ("Beräknad omsättning per år", _kr_or_blank(a["tax"]["expectedTurnover"])),
      ("Registrera för moms", _VAT_ANSWER_TEXT[vat]),
      ("Momsperiod, om ni registrerar er" if vat == "not_required" else "Momsperiod", _VAT_PERIOD_LABEL[a["tax"]["vatPeriod"]]),
    ),
    paragraph(
      f"Bolaget måste momsregistreras när omsättningen blir högre än {kr(VAT_THRESHOLD)} under ett kalenderår. "
      + "Vid vissa köp och försäljningar inom EU och vid omvänd skattskyldighet krävs registrering tidigare, oavsett omsättning."
    ),
    *([bold_paragraph(note)] if note else []),
  ]


def _fiscal_year(a: Answers, ctx: DocumentContext) -> list[DocBlock]:
  registration = ctx.get("registration")
  first = first_fiscal_year(a, registration["date"]) if registration else None
  follows = "Räkenskapsåret följer med automatiskt från Bolagsverket."
  return [
    heading("Räkenskapsår"),
    fields(
      ("Räkenskapsår", fiscal_year_short(a["fiscalYearStartMonth"])),
      ("Första räkenskapsåret", f"{first['from']} till {first['to']}" if first else BLANK),
    ),
    paragraph(follows if first else f"{follows} {first_fiscal_year_sentence(a)}"),
    *([bold_paragraph("Det första räkenskapsåret kan inte förlängas: det skulle bli längre än 18 månader.")] if first and first["extensionRefused"] else []),
  ]


def build_skatteverket(a: Answers, ctx: DocumentContext) -> FormationDocument:
  return {
    "slug": "skatteverket",
    "title": "Företagsregistrering hos Skatteverket",
    "subtitle": f"{company_name(a, ctx)}, {ctx['today']}",
    "blocks": [
      muted_paragraph(
        "Registreringen är gratis och tar upp till sex veckor. "
        + "Bara den som är registrerad som firmatecknare hos Bolagsverket kan använda e-tjänsten för bolaget."
      ),
      paragraph(
        'Gör det här när bolaget har fått sitt organisationsnummer. Använd e-tjänsten "F-skatt, moms, arbetsgivare och SNI-koder" '
        + "på verksamt.se (Företagsregistrering, SKV 4620). Registrera bolaget innan verksamheten börjar."
      ),
      fields(("Bolag", company_name(a, ctx)), ("Organisationsnummer", company_org_number(ctx) if ctx.get("registration") else BLANK)),
      heading("F-skatt"),
      fields(("Ansök om F-skatt", "Ja")),
      paragraph("Med F-skatt drar kunder som köper tjänster av bolaget inte skatt från betalningen."),
      *_vat(a),
      heading("Arbetsgivare"),
      fields(("Registrera som arbetsgivare", _EMPLOYER[a["tax"]["ownerSalary"]])),
      paragraph("En ägare som tar ut lön räknas som anställd. Då ska bolaget vara registrerat som arbetsgivare innan den första lönen betalas ut."),
      heading("Preliminär inkomstdeklaration"),
      fields(
        ("Beräknat överskott första räkenskapsåret", _kr_or_blank(a["tax"]["expectedProfit"])),
        ("Uppskov med preliminärskatten de tre första månaderna", "Välj själva"),
      ),
      paragraph(
        "Skatteverket räknar ut den preliminära skatt som bolaget betalar varje månad från det beräknade överskottet. "
        + "Nya företag kan be om uppskov de tre första månaderna, men bara i samband med registreringen."
      ),
      *_fiscal_year(a, ctx),
      heading("SNI-kod"),
      fields(("Verksamhet", business_sentence(a)), ("SNI-kod", "Välj i e-tjänsten utifrån verksamheten")),
      paragraph("Skatteverket väljer inte kod åt er. Sök fram koden i SCB:s SNI-sök (snisok.scb.se) utifrån verksamheten ovan. Ni kan ange flera koder."),
    ],
  }
