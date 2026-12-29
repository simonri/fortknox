"""Minutes of the board's first decisions, or the sole member's written decision (port of src/lib/formation/documents/styrelseprotokoll.ts). No
statute requires a constituent board meeting, but the registration application assures Bolagsverket that the reported chair, signatory rule
and VD match the company's decisions (ABF 4 §), so the minutes record those decisions for the founding archive (research notes 2026-11-19).
The aktiebok is opened as soon as all founders have signed the deed (ABL 5 kap. 8 §)."""

from api.corporate.formation.answers import Answers, Party, board_members, deputies, has_role, persons
from api.corporate.formation.document_model import (
  DocBlock,
  FormationDocument,
  SignaturePerson,
  bold_paragraph,
  fields,
  heading,
  muted_paragraph,
  paragraph,
  signatures,
)
from api.corporate.formation.documents.context import DocumentContext
from api.corporate.formation.documents.facts import bank_label, first_fiscal_year, first_fiscal_year_sentence, fiscal_year_text
from api.corporate.formation.documents.format import BLANK, company_name_with_status, company_org_number, join_names, kr, or_blank, party_name
from api.corporate.formation.documents.signatory import SIGNATORY_RULE_TEXT


def _signature(member: Party) -> SignaturePerson:
  return {"name": party_name(member), "caption": "Styrelseordförande" if has_role(member, "ordforande") else "Styrelseledamot"}


def _name_or_blank(party: Party | None) -> str:
  return party_name(party) if party else BLANK


def _sections(a: Answers, ctx: DocumentContext, members: list[Party], chair: Party | None) -> list[tuple[str, list[str]]]:
  """The decisions in order, each a title and its paragraphs."""
  multi = len(members) >= 2
  names = [party_name(p) for p in members]
  vd = next((p for p in persons(a) if has_role(p, "vd")), None)
  bank = bank_label(a) if a["bank"] != "other" else None
  registration = ctx.get("registration")
  first = first_fiscal_year(a, registration["date"]) if registration else None
  opening = (
    f"{party_name(chair) if chair else names[0]} öppnade mötet. Närvarande styrelseledamöter: {join_names(names)}."
    if multi
    else f"{_name_or_blank(next(iter(members), None))} är bolagets enda styrelseledamot och fattar följande beslut."
  )
  return [
    ("Öppnande", [opening]),
    *([("Val av ordförande", [f"Styrelsen valde {_name_or_blank(chair)} till styrelsens ordförande."])] if multi else []),
    (
      "Firmateckning",
      [f"{'Styrelsen beslutade' if multi else 'Jag beslutar'} att firman ska tecknas så här: {SIGNATORY_RULE_TEXT[a['signatoryRule']]}"],
    ),
    *([("Verkställande direktör", [f"{'Styrelsen utsåg' if multi else 'Jag utser'} {party_name(vd)} till verkställande direktör."])] if vd else []),
    (
      "Aktiebok",
      [
        "Aktieboken upprättas och de tecknade aktierna förs in i den (aktiebolagslagen 5 kap.). "
        + "Styrelsen ser till att aktieboken förs, bevaras och hålls tillgänglig."
      ],
    ),
    (
      "Bankkonto och bankintyg",
      [
        f"Aktiekapitalet, {kr(a['capital']['amount'])}, sätts in på ett särskilt konto för bolaget under bildande hos {bank or BLANK}. "
        + "Banken utfärdar ett elektroniskt bankintyg till registreringsärendet på verksamt.se."
      ],
    ),
    (
      "Räkenskapsår",
      [
        f"Bolagets räkenskapsår är {fiscal_year_text(a['fiscalYearStartMonth'])}, enligt bolagsordningen.",
        f"Det första räkenskapsåret är {first['from']} till {first['to']}." if first else first_fiscal_year_sentence(a),
      ],
    ),
    ("Avslutning", ["Inga fler frågor togs upp och mötet avslutades." if multi else "Inga fler beslut fattades."]),
  ]


def _signature_blocks(members: list[Party], chair: Party | None) -> list[DocBlock]:
  if len(members) < 2:
    sole = next(iter(members), None)
    return [heading("Underskrift"), signatures([{"name": _name_or_blank(sole), "caption": "Ensam styrelseledamot"}])]
  # The member who keeps the minutes signs first; the chair and the rest justify them.
  keeper = next(p for p in members if p is not chair)
  return [
    heading("Underskrifter"),
    bold_paragraph("Vid protokollet"),
    signatures([_signature(keeper)]),
    bold_paragraph("Justeras"),
    signatures([_signature(p) for p in members if p is not keeper]),
  ]


def build_styrelseprotokoll(a: Answers, ctx: DocumentContext) -> FormationDocument:
  members, deps = board_members(a), deputies(a)
  multi = len(members) >= 2
  chair = next((p for p in members if has_role(p, "ordforande")), None)
  names = [party_name(p) for p in members]
  blocks: list[DocBlock] = [
    muted_paragraph(
      "Ingen lag kräver ett konstituerande styrelsemöte. I registreringsansökan försäkrar ni att uppgifterna om ordförande, firmateckning "
      + "och VD stämmer med bolagets beslut. Det här protokollet visar de besluten. Spara det med stiftelsehandlingarna."
    ),
    fields(
      ("Bolag", company_name_with_status(a, ctx)),
      ("Organisationsnummer", company_org_number(ctx)),
      ("Datum", or_blank(ctx.get("deedDate"))),
      ("Plats", BLANK),
      ("Närvarande" if multi else "Styrelseledamot", join_names(names)),
      *([("Styrelsesuppleant", join_names([party_name(p) for p in deps]))] if deps else []),
    ),
  ]
  for number, (title, paragraphs) in enumerate(_sections(a, ctx, members, chair), 1):
    blocks += [heading(f"§ {number} {title}"), *(paragraph(text) for text in paragraphs)]
  return {
    "slug": "styrelseprotokoll",
    "title": "Protokoll från konstituerande styrelsemöte" if multi else "Beslut av ensam styrelseledamot",
    "subtitle": company_name_with_status(a, ctx),
    "blocks": [*blocks, *_signature_blocks(members, chair)],
  }
