"""A reference copy of the stiftelseurkund (port of src/lib/formation/documents/stiftelseurkund.ts). In the verksamt.se e-service the founders
enter the deed's data and the service creates and submits an electronic transcript that they sign; this copy carries the same values for the
company's own archive.

Sections and wording follow Bolagsverket's own template "Stiftelseurkund när aktierna betalas med pengar" (for electronic signing,
2023-07-10): Bildande av aktiebolaget, Aktieteckning with the amount per share, Företrädare och revisor, Stiftare, the electronic signatures.
Like the template it has no formation-costs clause: ABL 2 kap. 8 § asks for one only when the company pays more than the public fees and the
customary cost of drafting the deed."""

from collections.abc import Sequence

from api.corporate.formation.answers import MIN_SHARE_CAPITAL, Answers, Party, board_members, deputies, founders, quota_value
from api.corporate.formation.document_model import (
  DocBlock,
  FormationDocument,
  SignaturePerson,
  TableBlock,
  bold_paragraph,
  fields,
  heading,
  muted_paragraph,
  paragraph,
  signatures,
  table,
)
from api.corporate.formation.documents.context import DocumentContext
from api.corporate.formation.documents.format import (
  BLANK,
  company_name,
  count,
  display_personnummer,
  filled,
  kr,
  name_proposals,
  or_blank,
  party_id_number,
  party_name,
)


def _signatures_for(founder: Party) -> list[SignaturePerson]:
  if founder["type"] == "person":
    return [{"name": party_name(founder), "caption": "Stiftare"}]
  caption = f"För {party_name(founder)}, stiftare"
  return [{"name": name, "caption": caption} for name in filled(founder["signatories"]) or [BLANK]]


def founder_signatures(a: Answers) -> list[SignaturePerson]:
  """The people who sign for a founder: the person, or a company's signatories."""
  return [signature for founder in founders(a) for signature in _signatures_for(founder)]


def _person_table(people: Sequence[Party]) -> TableBlock:
  rows = [[or_blank(p["name"]), display_personnummer(p["personnummer"]), BLANK] for p in people]
  return table(["Namn", "Personnummer", "Postadress"], rows or [[BLANK, BLANK, BLANK]], [3, 2, 4])


def _subscription(a: Answers) -> list[DocBlock]:
  price, subscribers = quota_value(a), founders(a)
  subscribed = sum(f["shares"] for f in subscribers)
  return [
    heading("Aktieteckning"),
    paragraph("När stiftarna skriver under stiftelseurkunden tecknar de även följande aktier:"),
    table(
      ["Namn", "Person-/organisationsnummer", "Antal aktier", "Belopp"],
      [
        *([party_name(f), party_id_number(f), count(f["shares"]), kr(f["shares"] * price)] for f in subscribers),
        ["Summa", "", count(subscribed), kr(subscribed * price)],
      ],
      [3, 3, 2, 2],
    ),
    paragraph(
      f"De som tecknar aktier ska betala {kr(price)} för varje aktie. "
      + f"Aktierna betalas med pengar till ett särskilt konto i banken, totalt {kr(subscribed * price)}. "
      + f"Aktiekapitalet är {kr(a['capital']['amount'])} (minst {kr(MIN_SHARE_CAPITAL)})."
    ),
  ]


def _representatives(a: Answers) -> list[DocBlock]:
  members, deps, auditor = board_members(a), deputies(a), a["auditor"]
  return [
    heading("Företrädare och revisor"),
    bold_paragraph("Styrelseledamot" if len(members) == 1 else "Styrelseledamöter"),
    _person_table(members),
    *([bold_paragraph("Styrelsesuppleant" if len(deps) == 1 else "Styrelsesuppleanter"), _person_table(deps)] if deps else []),
    bold_paragraph("Revisor"),
    fields(("Namn", or_blank(auditor["name"])), ("Personnummer eller organisationsnummer", BLANK), ("Postadress", BLANK))
    if auditor["has"]
    else paragraph("Bolaget ska inte ha någon revisor."),
  ]


def build_stiftelseurkund(a: Answers, ctx: DocumentContext) -> FormationDocument:
  proposals = name_proposals(a)
  first_name = proposals[0] if proposals else company_name(a, ctx)
  subscribers = founders(a)
  return {
    "slug": "stiftelseurkund",
    "title": "Stiftelseurkund",
    "subtitle": f"Referenskopia för {first_name} under bildande. "
    + "verksamt.se skapar den elektroniska stiftelseurkunden som ni skriver under, från samma uppgifter.",
    "blocks": [
      heading("Bildande av aktiebolaget"),
      paragraph(
        f"Undertecknade stiftare är överens om att bilda ett aktiebolag med företagsnamnet {first_name}. "
        + "Företagets bestämmelser står i den bifogade bolagsordningen."
      ),
      *([muted_paragraph(f"Övriga namnförslag i turordning: {', '.join(proposals[1:])}.")] if len(proposals) > 1 else []),
      *_subscription(a),
      *_representatives(a),
      heading("Stiftare"),
      table(["Namn", "Person-/organisationsnummer"], [[party_name(f), party_id_number(f)] for f in subscribers], [3, 2]),
      *(
        [muted_paragraph("Om stiftaren är en juridisk person står organisationsnumret och namnet.")] if any(f["type"] == "company" for f in subscribers) else []
      ),
      heading("Elektronisk underskrift av stiftarna"),
      paragraph(
        "Om stiftaren är en juridisk person skriver den eller de som är firmatecknare under. "
        + "Aktiebolaget är bildat när alla stiftare har skrivit under stiftelseurkunden."
      ),
      fields(("Datum", or_blank(ctx.get("deedDate")))),
      signatures(founder_signatures(a) or [{"name": BLANK, "caption": "Stiftare"}]),
    ],
  }
