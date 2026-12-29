"""bolaget.md: the founder's planned company as plain markdown, for their own AI assistant next to the start-company skill (port of
src/lib/formation/documents/bolaget-md.ts). Personnummer hide their last four digits: the file leaves Fortknox, and the skill tells the
assistant never to type another person's number anyway."""

from typing import Final, Literal

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.corporate.formation.answers import Answers, Party, board_members, deputies, founders, quota_value
from api.corporate.formation.documents.answer_sheet import involved_persons
from api.corporate.formation.documents.context import DocumentContext, Registration
from api.corporate.formation.documents.facts import (
  BENEFICIAL_OWNER_FEE,
  REGISTRATION_FEE,
  bank_label,
  board_limits,
  capital_limits,
  first_fiscal_year,
  first_fiscal_year_short,
  fiscal_year_short,
  ownership_percent,
  role_labels,
)
from api.corporate.formation.documents.format import (
  BLANK,
  business_sentence,
  company_name,
  count,
  display_org_number,
  filled,
  kr,
  masked_personnummer,
  name_proposals,
  or_blank,
  party_name,
  percent_text,
)
from api.corporate.formation.documents.signatory import SIGNATORY_RULE_TEXT
from api.corporate.formation.documents.skatteverket import VatAnswer, vat_answer
from api.corporate.formation.rules import BeneficialOwner, beneficial_owners

_LINE_BREAK = js_re(r"\r?\n")

_OWNER_SALARY: Final[dict[Literal["now", "later", "no"], str]] = {
  "now": "ägaren tar ut lön från start, registrera som arbetsgivare nu",
  "later": "lön senare, registrera som arbetsgivare innan första lönen",
  "no": "ingen lön planerad",
}
_VAT_PERIOD: Final[dict[Literal["month", "quarter", "year"], str]] = {"month": "månad", "quarter": "kvartal", "year": "helår"}
_VAT: Final[dict[VatAnswer, str]] = {
  "register": "registrera",
  "not_required": "inte nödvändigt under 120 000 kr per kalenderår, frivilligt går",
  "unknown": "inte bestämt",
}


def cell(text: str) -> str:
  """Keeps a value from breaking a markdown table row: backslashes first, then pipes, then line breaks."""
  return _LINE_BREAK.sub(" ", text.replace("\\", "\\\\").replace("|", "\\|"))


def _id_of(p: Party) -> str:
  return masked_personnummer(p["personnummer"]) if p["type"] == "person" else display_org_number(p["orgNumber"])


def _postal_address(a: Answers) -> str:
  address = a["address"]
  parts = [f"c/o {address['co']}" if address["co"] else "", address["street"], js_trim(f"{address['postalCode']} {address['city']}")]
  return ", ".join(part for part in parts if js_trim(part)) or BLANK


def _company(a: Answers, registered: Registration | None) -> list[str]:
  proposals = ", ".join(f"{i}. {n}" for i, n in enumerate(name_proposals(a), 1)) or BLANK
  status = (
    f"- Registrerat: {registered['date']}, organisationsnummer {display_org_number(registered['orgNumber'])}, namn {registered['name']}"
    if registered
    else "- Status: under bildande, inte registrerat än"
  )
  contact = a["contact"]
  return [
    "## Företaget",
    "",
    status,
    f"- Namnförslag i turordning: {proposals}",
    f"- Verksamhet: {business_sentence(a)}",
    f"- Säte (kommun): {or_blank(a['seat'])}",
    f"- Postadress: {_postal_address(a)}",
    f"- Företagets e-post: {or_blank(a['companyEmail'])}",
    f"- Kontaktperson i ärendet: {or_blank(contact['name'])}, {or_blank(contact['email'])}, {or_blank(contact['phone'])}",
    "",
  ]


def _shares(a: Answers) -> list[str]:
  limits = capital_limits(a)
  owners = founders(a)
  rows = [f"| {cell(party_name(f))} | {_id_of(f)} | {count(f['shares'])} | {percent_text(ownership_percent(a, f))} |" for f in owners]
  return [
    "## Aktier och ägare",
    "",
    f"- Aktiekapital: {kr(a['capital']['amount'])}, betalas i pengar",
    f"- Antal aktier: {count(a['capital']['shares'])}, kvotvärde {kr(quota_value(a))} per aktie, ett aktieslag",
    f"- Bolagsordningens gränser: aktiekapital {kr(limits['capitalMin'])} till {kr(limits['capitalMax'])}, "
    + f"aktier {count(limits['sharesMin'])} till {count(limits['sharesMax'])}",
    "",
    "| Stiftare | Person-/organisationsnummer | Aktier | Andel |",
    "|---|---|---|---|",
    *(rows or [f"| {BLANK} | {BLANK} | {BLANK} | {BLANK} |"]),
    "",
    *(f"- {party_name(f)} skriver under genom: {', '.join(filled(f['signatories'])) or BLANK}" for f in owners if f["type"] == "company"),
    "",
  ]


def _board(a: Answers, registered: Registration | None) -> list[str]:
  limits = board_limits(a)
  rows = [f"| {cell(party_name(p))} | {masked_personnummer(p['personnummer'])} | {', '.join(role_labels(p))} |" for p in involved_persons(a)]
  auditor = or_blank(a["auditor"]["name"]) if a["auditor"]["has"] else "ingen, bolagsordningen säger att bolaget inte ska ha revisor"
  if registered:
    year = first_fiscal_year(a, registered["date"])
    first_year = f"{year['from']} till {year['to']}"
  else:
    first_year = first_fiscal_year_short(a).lower()
  return [
    "## Styrelse och roller",
    "",
    f"- Styrelseledamöter: {', '.join(party_name(p) for p in board_members(a)) or BLANK}",
    f"- Styrelsesuppleanter: {', '.join(party_name(p) for p in deputies(a)) or 'inga'}",
    f"- Bolagsordningens gränser: {limits['membersMin']} till {limits['membersMax']} ledamöter, "
    + f"{limits['deputiesMin']} till {limits['deputiesMax']} suppleanter",
    "",
    "| Person | Personnummer | Roller |",
    "|---|---|---|",
    *(rows or [f"| {BLANK} | {BLANK} | {BLANK} |"]),
    "",
    f"- Firmateckning: {SIGNATORY_RULE_TEXT[a['signatoryRule']]}",
    f"- Revisor: {auditor}",
    f"- Kallelse till bolagsstämma: {'e-post eller brev med posten' if a['noticeByEmail'] else 'brev med posten'}",
    f"- Räkenskapsår: {fiscal_year_short(a['fiscalYearStartMonth'])}",
    f"- Första räkenskapsåret: {first_year}",
    "",
  ]


def _beneficial_owner(o: BeneficialOwner) -> str:
  how = "genom egna aktier" if o["via"] == "direct" else f"genom {or_blank(o.get('throughCompany'))}"
  return f"- {o['name']}: {percent_text(o['percent'])} av rösterna, {how}"


def _authorities(a: Answers, name: str) -> list[str]:
  tax = a["tax"]
  turnover, profit = tax["expectedTurnover"], tax["expectedProfit"]
  return [
    "## Verkliga huvudmän",
    "",
    *([_beneficial_owner(o) for o in beneficial_owners(a)] or ["- Ingen person äger eller kontrollerar mer än 25 procent"]),
    "",
    "## Bank",
    "",
    f"- Bank: {bank_label(a) or 'inte vald'}",
    f"- Kontot öppnas för {name} under bildande, och {kr(a['capital']['amount'])} sätts in",
    "",
    "## Skatteverket",
    "",
    "- F-skatt: ja",
    f"- Beräknad omsättning per år: {'inte angiven' if turnover is None else kr(turnover)}",
    f"- Moms: {_VAT[vat_answer(a)]}, momsperiod {_VAT_PERIOD[tax['vatPeriod']]}",
    f"- Arbetsgivare: {_OWNER_SALARY[tax['ownerSalary']]}",
    f"- Beräknat överskott första året: {'inte angivet' if profit is None else kr(profit)}",
    "- SNI-kod: väljs i Skatteverkets e-tjänst utifrån verksamheten",
    "",
  ]


def _next_steps(a: Answers, name: str, registered: Registration | None) -> list[str]:
  if registered:
    return [
      'Registrera bolaget hos Skatteverket i e-tjänsten "F-skatt, moms, arbetsgivare och SNI-koder" på verksamt.se. '
      + "Bara en firmatecknare som är registrerad hos Bolagsverket kan göra det. Gratis, upp till sex veckor.",
      "Banken flyttar aktiekapitalet till bolagets konto när bolaget är registrerat.",
      f"Bokföringen börjar den dag bolaget registrerades, {registered['date']}.",
      "Spara stiftelseurkunden, bolagsordningen, styrelseprotokollet och aktieboken tillsammans.",
    ]
  return [
    f"Kontakta banken först: öppna ett konto för {name} under bildande, sätt in {kr(a['capital']['amount'])} "
    + "och be om ett elektroniskt bankintyg och kontaktpersonens e-postadress.",
    'Fyll i "Registrera aktiebolag med pengar" på verksamt.se, steg 1 till 13. Utkastet sparas vid varje Nästa.',
    f"Alla stiftare skriver under stiftelseurkunden med e-legitimation. Betala {kr(REGISTRATION_FEE)} för registreringen "
    + f"och {kr(BENEFICIAL_OWNER_FEE)} för anmälan av verklig huvudman. Ansökan måste komma in inom sex månader från underskriften.",
    "Styrelsen upprättar aktieboken samma dag som alla stiftare har skrivit under.",
    "Vänta på Bolagsverket, ungefär 8 arbetsdagar från att ansökan och betalningen kommit in.",
    "Registrera bolaget hos Skatteverket när organisationsnumret har kommit: F-skatt, moms och arbetsgivare.",
    "Bokföringen börjar den dag Bolagsverket registrerar bolaget.",
  ]


def build_bolaget_markdown(a: Answers, ctx: DocumentContext) -> str:
  name = company_name(a, ctx)
  registered = ctx.get("registration")
  lines = [
    "# bolaget.md",
    "",
    f"Uppgifter om aktiebolaget {name}, sparade från Fortknox {ctx['today']}. Personnummer visas bara med de fyra sista siffrorna.",
    "",
    *_company(a, registered),
    *_shares(a),
    *_board(a, registered),
    *_authorities(a, name),
    "## Nästa steg",
    "",
    *(f"{i}. {step}" for i, step in enumerate(_next_steps(a, name, registered), 1)),
    "",
  ]
  return "\n".join(lines)
