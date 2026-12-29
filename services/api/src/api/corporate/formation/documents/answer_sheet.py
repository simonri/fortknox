"""How to fill in verksamt.se ("Så fyller du i verksamt.se"): what to type in each of the 13 steps of Bolagsverket's e-service "Registrera
aktiebolag med pengar" (port of src/lib/formation/documents/answer-sheet.ts).

Steps 1 to 4 use the field labels of the live e-service (2026-11-19). Steps 5 to 13 use plain labels from the law and Bolagsverket's pages,
and the document says their names may differ."""

from typing import Final

from api.common.zod import js_trim
from api.corporate.formation.answers import Answers, Party, founders, persons, quota_value
from api.corporate.formation.document_model import DocBlock, FormationDocument, HeadingBlock, bold_paragraph, fields, heading, paragraph
from api.corporate.formation.documents.context import DocumentContext
from api.corporate.formation.documents.facts import (
  BENEFICIAL_OWNER_FEE,
  REGISTRATION_FEE,
  bank_label,
  board_limits,
  capital_limits,
  first_fiscal_year_short,
  fiscal_year_short,
  role_labels,
)
from api.corporate.formation.documents.format import (
  BLANK,
  business_sentence,
  count,
  display_org_number,
  display_personnummer,
  filled,
  kr,
  name_proposals,
  or_blank,
  party_name,
  percent_text,
  subtitle_for,
)
from api.corporate.formation.documents.signatory import SIGNATORY_RULE_TEXT
from api.corporate.formation.rules import beneficial_owners
from api.money import to_double

VERKSAMT_STEPS: Final = (
  "Kontaktuppgifter i ärendet",
  "Företagets adress",
  "Namnförslag och verksamhet",
  "Personer i företaget",
  "Firmateckning",
  "Aktiekapital och aktier",
  "Revisorer",
  "Säte, kallelse och räkenskapsår",
  "Frivilliga bestämmelser",
  "Verkliga huvudmän",
  "Sammanställning",
  "Bankintyg",
  "Skriv under och skicka in",
)


def _step(n: int) -> HeadingBlock:
  return heading(f"{n}. {VERKSAMT_STEPS[n - 1]}")


def involved_persons(a: Answers) -> list[Party]:
  """People with a share or a role, in the order the founder entered them."""
  return [p for p in persons(a) if p["shares"] > 0 or p["roles"]]


def _signatory_names(c: Party) -> str:
  return ", ".join(filled(c["signatories"])) or BLANK


def _step_persons(a: Answers) -> list[DocBlock]:
  limits = board_limits(a)
  blocks: list[DocBlock] = [
    _step(4),
    paragraph("Gränserna för styrelsen hamnar i bolagsordningen. Fälten har ett förslag som du kan ändra."),
    fields(
      ("Styrelseledamöter, lägst", str(limits["membersMin"])),
      ("Styrelseledamöter, högst", str(limits["membersMax"])),
      ("Styrelsesuppleanter, lägst", str(limits["deputiesMin"])),
      ("Styrelsesuppleanter, högst", str(limits["deputiesMax"])),
    ),
    paragraph('Välj "Lägg till person" för var och en nedan och svara Ja på frågan om svenskt personnummer. Namn och adress hämtas från folkbokföringen.'),
  ]
  people = involved_persons(a)
  for i, p in enumerate(people, 1):
    blocks += [
      bold_paragraph(f"Person {i}: {party_name(p)}"),
      fields(
        ("Personnummer (ååååmmdd-nnnn)", display_personnummer(p["personnummer"])),
        ("Roller att kryssa i", ", ".join(role_labels(p)) or BLANK),
      ),
    ]
  companies = [f for f in founders(a) if f["type"] == "company"]
  for i, c in enumerate(companies, 1):
    blocks += [
      bold_paragraph(f"Företag som är stiftare {i}: {party_name(c)}"),
      fields(
        ("Organisationsnummer (nnnnnn-nnnn)", display_org_number(c["orgNumber"])),
        ("Firmatecknare", _signatory_names(c)),
        ("Roll", "Stiftare"),
      ),
    ]
  if not people and not companies:
    blocks.append(fields(("Personer", BLANK)))
  return blocks


def _step_capital(a: Answers) -> list[DocBlock]:
  limits = capital_limits(a)
  quota = quota_value(a)
  return [
    _step(6),
    fields(
      ("Aktiekapital", kr(a["capital"]["amount"])),
      ("Antal aktier", count(a["capital"]["shares"])),
      ("Aktiekapital, lägst", kr(limits["capitalMin"])),
      ("Aktiekapital, högst", kr(limits["capitalMax"])),
      ("Antal aktier, lägst", count(limits["sharesMin"])),
      ("Antal aktier, högst", count(limits["sharesMax"])),
      ("Belopp att betala per aktie", kr(quota)),
      ("Aktierna betalas med", "Pengar"),
      # The TS's double product, whose shortest digits kr() rounds.
      *((f"Aktier som {party_name(f)} tecknar", f"{count(f['shares'])} ({kr(f['shares'] * to_double(quota))})") for f in founders(a)),
    ),
  ]


def _step_beneficial_owners(a: Answers) -> list[DocBlock]:
  owners = beneficial_owners(a)
  blocks: list[DocBlock] = [_step(10)]
  if not owners:
    blocks.append(fields(("Verklig huvudman", "Ingen person äger eller kontrollerar mer än 25 procent")))
  for i, o in enumerate(owners, 1):
    blocks += [
      bold_paragraph(f"Verklig huvudman {i}: {or_blank(o['name'])}"),
      fields(
        ("Andel av rösterna", percent_text(o["percent"])),
        ("Hur", "Genom egna aktier" if o["via"] == "direct" else f"Genom {or_blank(o.get('throughCompany'))}"),
        ("Medborgarskap", BLANK),
        ("Land där personen bor", BLANK),
      ),
    ]
  blocks.append(paragraph("Aktier som nära familjemedlemmar äger räknas ihop. Lägg till en person här om familjens aktier tillsammans är mer än 25 procent."))
  return blocks


def _signing(f: Party) -> str:
  if f["type"] == "person":
    return "Skriver under som stiftare med e-legitimation"
  return f"Skriver under som stiftare genom sin firmatecknare: {_signatory_names(f)}"


def _step_sign(a: Answers) -> list[DocBlock]:
  return [
    _step(13),
    paragraph("Alla stiftare skriver under stiftelseurkunden. Den gäller när alla har skrivit under."),
    fields(
      *([(party_name(f), _signing(f)) for f in founders(a)] or [("Stiftare", BLANK)]),
      ("Avgift för registreringen", kr(REGISTRATION_FEE)),
      ("Avgift för anmälan av verklig huvudman", kr(BENEFICIAL_OWNER_FEE)),
      ("Totalt att betala", kr(REGISTRATION_FEE + BENEFICIAL_OWNER_FEE)),
    ),
    paragraph(
      "Betala i samma veva. Bolagsverkets handläggning börjar när både ansökan och betalningen har kommit in. "
      + "Ansökan måste komma in inom sex månader från att stiftelseurkunden skrevs under."
    ),
  ]


def build_answer_sheet(a: Answers, ctx: DocumentContext) -> FormationDocument:
  proposals = name_proposals(a)
  capital = kr(a["capital"]["amount"])
  signatory_rule = SIGNATORY_RULE_TEXT[a["signatoryRule"]]
  bank = bank_label(a)
  city = js_trim(a["address"]["city"])
  company_email = js_trim(a["companyEmail"])

  blocks: list[DocBlock] = [
    {"kind": "paragraph", "text": "Fältnamnen i steg 5 till 13 kan heta lite annorlunda i e-tjänsten.", "muted": True},
    paragraph(
      'Logga in på verksamt.se och välj "Registrera aktiebolag med pengar". Utkastet sparas varje gång du klickar Nästa. '
      + "Senare steg öppnas när de tidigare är klara."
    ),
    _step(1),
    fields(
      ("Förnamn och efternamn", or_blank(a["contact"]["name"])),
      ("E-postadress", or_blank(a["contact"]["email"])),
      ("Bekräfta e-postadress", or_blank(a["contact"]["email"])),
      ("Telefonnummer med landskod", or_blank(a["contact"]["phone"])),
    ),
    _step(2),
    fields(
      ("C/o (valfri)", js_trim(a["address"]["co"]) or "Lämna tomt"),
      ("Adress", or_blank(a["address"]["street"])),
      ("Postnummer", or_blank(a["address"]["postalCode"])),
      ("Postort", f"Fylls i automatiskt ({city})" if city else "Fylls i automatiskt"),
      ("E-postadress (valfri)", company_email or "Lämna tomt"),
      *([("Bekräfta e-postadress", company_email)] if company_email else []),
    ),
    _step(3),
    paragraph(
      "Skriv namnförslagen i den här ordningen. Bolagsverket granskar dem i tur och ordning. "
      + 'Fältet för verksamheten börjar redan med "Aktiebolaget ska bedriva": skriv resten av meningen.'
    ),
    fields(
      *((f"Namnförslag {i}", name) for i, name in enumerate(proposals or [BLANK], 1)),
      ("Verksamhetsbeskrivning", business_sentence(a)),
    ),
    *_step_persons(a),
    _step(5),
    fields(("Firmateckning", signatory_rule)),
    *_step_capital(a),
    _step(7),
    fields(("Ska bolaget ha revisor?", "Ja"), ("Revisor", or_blank(a["auditor"]["name"])))
    if a["auditor"]["has"]
    else fields(("Ska bolaget ha revisor?", "Nej")),
    _step(8),
    fields(
      ("Säte (kommun)", or_blank(a["seat"])),
      ("Kallelse till bolagsstämma", "Genom e-post eller brev med posten" if a["noticeByEmail"] else "Genom brev med posten"),
      ("Räkenskapsår", fiscal_year_short(a["fiscalYearStartMonth"])),
      ("Första räkenskapsåret", first_fiscal_year_short(a)),
    ),
    _step(9),
    fields(("Frivilliga bestämmelser", "Inga")),
    *_step_beneficial_owners(a),
    _step(11),
    paragraph("Jämför sammanställningen med det här dokumentet innan du går vidare."),
    fields(
      ("Namnförslag 1", proposals[0] if proposals else BLANK),
      ("Aktiekapital", capital),
      ("Antal aktier", count(a["capital"]["shares"])),
      ("Firmateckning", signatory_rule),
    ),
    _step(12),
    fields(
      *([("Bank", bank)] if bank and a["bank"] != "other" else []),
      ("E-postadress till kontaktpersonen på banken", "business@lunar.app (Lunars adress för bankintyg)" if a["bank"] == "lunar" else BLANK),
      ("Insatt belopp", capital),
    ),
    paragraph("Banken ger dig e-postadressen. Kontaktpersonen får en förfrågan från e-tjänsten och lägger in bankintyget i ärendet. Sedan kan du gå vidare."),
    *_step_sign(a),
  ]
  return {"slug": "verksamt", "title": "Så fyller du i verksamt.se", "subtitle": subtitle_for(a, ctx), "blocks": blocks}
