"""The founder's checklist for the bank (port of src/lib/formation/documents/bank.ts): open an account for the company "under bildande",
deposit the share capital, have the bank issue the electronic bankintyg into the verksamt.se case.

Bank facts come from each bank's own pages (2026-11-19): SEB, Swedbank, Nordea, Lunar and Svea. Handelsbanken, Danske Bank and other banks
get the generic list only. Only banks connected to Bolagsverket's bankintygstjänst can issue the certificate electronically; no public list
of them exists. The bankintyg states whether any withdrawal has been made from the account."""

from typing import Final

from api.corporate.formation.answers import Answers, BankId, board_members, deputies
from api.corporate.formation.document_model import DocBlock, FormationDocument, bullets, fields, heading, numbered
from api.corporate.formation.documents.context import DocumentContext
from api.corporate.formation.documents.facts import bank_label
from api.corporate.formation.documents.format import BLANK, business_sentence, company_name, join_names, kr, party_name
from api.corporate.formation.rules import beneficial_owners

# What each bank's own pages say about its formation flow.
BANK_NOTES: Final[dict[BankId, tuple[str, ...]]] = {
  "seb": (
    "SEB tar ut en startavgift på 2 500 kr.",
    "Kontot tar 1 till 2 veckor och hela processen 4 till 6 veckor.",
    "Banken håller ett digitalt kundmöte och kreditprövar styrelsen, firmatecknarna och ägarna.",
    "Bankintyget kommer ungefär två bankdagar efter insättningen.",
    "Skriv företagsnamnet exakt likadant i SEB:s ansökan och på verksamt.se.",
  ),
  "swedbank": (
    "Swedbank tar ut 2 500 kr.",
    "Banken skriver att det tar ungefär 4 till 6 veckor innan ni hör av den.",
    "Alla firmatecknare besöker ett bankkontor.",
  ),
  "nordea": (
    "Fyll i verksamt.se fram till steget Bankintyg först.",
    "Bifoga dokumenten från e-tjänsten i Nordeas digitala ansökan.",
    "Bankintyget kostar 625 kr.",
  ),
  "lunar": (
    "Lunar använder adressen business@lunar.app för bankintyget. Skriv den i steg 12.",
    "Lunar kontrollerar ett uppladdat kvitto på överföringen.",
    "Bankintyget kostar 495 kr. Det finns ingen fast handläggningstid.",
  ),
  "svea": (
    "Svea Banks kundkontroll tar ungefär 3 arbetsdagar.",
    "Bankintyget kan komma samma dag som insättningen.",
  ),
}


def build_bank_checklist(a: Answers, ctx: DocumentContext) -> FormationDocument:
  name = company_name(a, ctx)
  bank = bank_label(a)
  notes = BANK_NOTES.get(a["bank"])
  capital = kr(a["capital"]["amount"])
  turnover = a["tax"]["expectedTurnover"]
  owners = beneficial_owners(a)
  board = [*board_members(a), *deputies(a)]

  blocks: list[DocBlock] = [
    heading("Det här gör ni"),
    numbered(
      [
        f"Öppna ett konto för {name} under bildande.",
        f"Sätt in aktiekapitalet, {capital}, på kontot.",
        "Be banken utfärda ett elektroniskt bankintyg till ärendet på verksamt.se. "
        + "Bara banker som är anslutna till Bolagsverkets bankintygstjänst kan göra det, så fråga först.",
        "Be om e-postadressen till er kontaktperson på banken. Den skriver ni in i steg 12, Bankintyg, i e-tjänsten.",
        "Ta inte ut pengar från kontot innan bolaget är registrerat. Bankintyget visar om något uttag har gjorts.",
        "Fråga banken vad det kostar och hur lång tid det tar.",
      ]
    ),
    heading("Ha det här redo"),
    bullets(
      [
        "Legitimation för var och en av er.",
        "Namn och personnummer för styrelsen och firmatecknarna.",
        "Vilka som är verkliga huvudmän.",
        "Vad bolaget ska göra och hur mycket ni räknar med att sälja för.",
        "Varifrån pengarna till aktiekapitalet kommer.",
      ]
    ),
    fields(
      ("Företagsnamn", f"{name} under bildande"),
      ("Aktiekapital", capital),
      ("Styrelseledamöter och suppleanter", join_names([party_name(p) for p in board])),
      ("Verkliga huvudmän", join_names([o["name"] for o in owners]) if owners else "Ingen person äger eller kontrollerar mer än 25 procent"),
      ("Verksamhet", business_sentence(a)),
      ("Beräknad omsättning per år", BLANK if turnover is None else kr(turnover)),
    ),
  ]
  if bank and notes:
    blocks += [heading(f"Om {bank}"), bullets(notes)]

  return {"slug": "bank", "title": "Checklista för banken", "subtitle": f"{name}, {bank}" if bank and a["bank"] != "other" else name, "blocks": blocks}
