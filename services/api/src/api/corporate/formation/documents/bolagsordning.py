"""The bolagsordning (port of src/lib/formation/documents/bolagsordning.ts), mirroring the structure and wording of Bolagsverket's templates
"Bolagsordning för aktiebolag med revisor" and "... utan revisor" (the latter replaces section 7 with a sentence that the company has no
auditor). Capital and share counts are written as min and max: the founding values as the floor and four times them as the ceiling."""

from typing import Final

from api.corporate.formation.answers import Answers
from api.corporate.formation.document_model import FormationDocument, heading, numbered, paragraph
from api.corporate.formation.documents.context import DocumentContext
from api.corporate.formation.documents.facts import board_limits, capital_limits, fiscal_year_text
from api.corporate.formation.documents.format import business_sentence, company_name, count, kronor, or_blank, subtitle_for

ANNUAL_MEETING_ITEMS: Final = (
  "öppnas av den som ska göra det",
  "välja ordförande för stämman",
  "godkänna den upprättade röstlängden",
  "välja minst en justerare (när det krävs)",
  "pröva om stämman blivit kallad i rätt tid och på rätt sätt",
  "godkänna dagordningen",
  "besluta, när årsredovisningen och eventuell revisionsberättelse presenterats, a) att fastställa resultaträkningen och balansräkningen, "
  + "b) hur aktiebolagets vinst eller förlust enligt den fastställda balansräkningen ska disponeras, "
  + "c) om ansvarsfrihet ska ges till var och en av dem som tjänstgjort som styrelseledamot eller verkställande direktör",
  "besluta om arvode till styrelsen och eventuell revisor",
  "besluta hur många styrelseledamöter och eventuella styrelsesuppleanter som styrelsen ska ha",
  "välja styrelse (om mandattiden gått ut)",
  "välja revisor (när det krävs eller om mandattiden gått ut)",
  "ta upp andra ärenden som står i aktiebolagslagen (2005:551) eller i bolagsordningen",
)


def notice_sentence(a: Answers) -> str:
  return "Kallelse sker genom e-post eller brev med posten." if a["noticeByEmail"] else "Kallelse sker genom brev med posten."


def auditor_clause(a: Answers) -> str:
  if not a["auditor"]["has"]:
    return "Aktiebolaget ska inte ha någon revisor."
  return (
    "Aktiebolaget ska ha lägst 1 och högst 2 revisorer med lägst 0 och högst 2 revisorssuppleanter. "
    + "Revisorn ska granska aktiebolagets årsredovisning och räkenskaper samt styrelsens och eventuell verkställande direktörs förvaltning."
  )


def build_bolagsordning(a: Answers, ctx: DocumentContext) -> FormationDocument:
  name = company_name(a, ctx)
  board = board_limits(a)
  capital = capital_limits(a)
  return {
    "slug": "bolagsordning",
    "title": f"Bolagsordning för {name}",
    "subtitle": subtitle_for(a, ctx),
    "blocks": [
      heading("1. Företagsnamn"),
      paragraph(f"Aktiebolagets företagsnamn är {name}."),
      heading("2. Styrelsens säte"),
      paragraph(f"Styrelsen har sitt säte i {or_blank(a['seat'])}."),
      heading("3. Verksamhet"),
      paragraph(business_sentence(a)),
      heading("4. Aktiekapital"),
      paragraph(f"Aktiekapitalet ska vara lägst {kronor(capital['capitalMin'])} kronor och högst {kronor(capital['capitalMax'])} kronor."),
      heading("5. Antal aktier"),
      paragraph(f"Antalet aktier ska vara lägst {count(capital['sharesMin'])} och högst {count(capital['sharesMax'])}."),
      heading("6. Styrelse"),
      paragraph(
        f"Styrelsen ska ha lägst {board['membersMin']} och högst {board['membersMax']} styrelseledamöter "
        + f"med lägst {board['deputiesMin']} och högst {board['deputiesMax']} styrelsesuppleanter."
      ),
      heading("7. Revisor"),
      paragraph(auditor_clause(a)),
      heading("8. Räkenskapsår"),
      paragraph(f"Aktiebolagets räkenskapsår är {fiscal_year_text(a['fiscalYearStartMonth'])}."),
      heading("9. Ärenden på årsstämman"),
      paragraph("Årsstämman ska:"),
      numbered(ANNUAL_MEETING_ITEMS),
      heading("10. Kallelse till bolagsstämma"),
      paragraph(notice_sentence(a)),
    ],
  }
