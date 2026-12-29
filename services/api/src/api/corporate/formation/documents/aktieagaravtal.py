"""A plain, balanced shareholders' agreement template between the founders (port of src/lib/formation/documents/aktieagaravtal.ts). It is a
contract, not a statutory document: every choice the founders have to make stays a visible blank line, and the document states no legal
facts. The footer tells them to have a lawyer read it."""

from typing import Final

from api.corporate.formation.answers import Answers, board_members, deputies, founders
from api.corporate.formation.document_model import DocBlock, FormationDocument, SignaturePerson, bullets, fields, heading, paragraph, table
from api.corporate.formation.documents.context import DocumentContext
from api.corporate.formation.documents.facts import ownership_percent
from api.corporate.formation.documents.format import (
  BLANK,
  business_sentence,
  company_name,
  company_name_with_status,
  company_org_number,
  count,
  filled,
  join_names,
  party_id_number,
  party_name,
  percent_text,
)
from api.corporate.formation.documents.signatory import SIGNATORY_RULE_TEXT

AKTIEAGARAVTAL_FOOTER: Final = "Mall från Fortknox. Låt en jurist läsa igenom avtalet innan ni skriver under."


def _party_signatures(a: Answers) -> list[SignaturePerson]:
  """Each party signs; a founding company signs through its signatories."""
  out: list[SignaturePerson] = []
  for f in founders(a):
    if f["type"] == "person":
      out.append({"name": party_name(f), "caption": "Part"})
    else:
      out.extend({"name": name, "caption": f"För {party_name(f)}"} for name in filled(f["signatories"]) or [BLANK])
  return out


def build_aktieagaravtal(a: Answers, ctx: DocumentContext) -> FormationDocument:
  name = company_name(a, ctx)
  owners = founders(a)
  members = join_names([party_name(p) for p in board_members(a)])
  deps = [party_name(p) for p in deputies(a)]
  deputies_text = f", med {join_names(deps)} som suppleant" if deps else ""

  blocks: list[DocBlock] = [
    heading("1. Parter"),
    paragraph("Det här avtalet gäller mellan följande aktieägare, var för sig kallade part och tillsammans parterna:"),
    table(
      ["Part", "Person-/organisationsnummer", "Adress"],
      [[party_name(f), party_id_number(f), BLANK] for f in owners] or [[BLANK, BLANK, BLANK]],
      [3, 2, 4],
    ),
    fields(("Bolaget", company_name_with_status(a, ctx)), ("Organisationsnummer", company_org_number(ctx))),
    heading("2. Bakgrund och syfte"),
    paragraph(f"Parterna äger tillsammans alla aktier i {name}. {business_sentence(a)}"),
    paragraph(
      "Syftet med avtalet är att bestämma hur parterna äger och styr bolaget tillsammans. "
      + "Parterna ska rösta på bolagsstämman och agera i styrelsen så att avtalet följs."
    ),
    heading("3. Ägande"),
    table(
      ["Part", "Antal aktier", "Andel"],
      [[party_name(f), count(f["shares"]), percent_text(ownership_percent(a, f))] for f in owners],
      [4, 2, 2],
    ),
    heading("4. Styrelse och firmateckning"),
    paragraph(f"Styrelsen består vid start av {members}{deputies_text}."),
    paragraph(
      f"Varje part som äger minst {BLANK} procent av aktierna har rätt att föreslå en styrelseledamot. De andra parterna ska rösta för den som föreslås."
    ),
    paragraph(f"Firmateckning: {SIGNATORY_RULE_TEXT[a['signatoryRule']]}"),
    heading("5. Beslut som kräver enighet"),
    paragraph("Följande beslut kräver att alla parter är överens, på bolagsstämman eller i styrelsen:"),
    bullets(
      [
        "ändring av bolagsordningen",
        "nyemission, ökning eller minskning av aktiekapitalet",
        "utdelning och andra värdeöverföringar till aktieägarna",
        "försäljning av bolagets verksamhet eller en väsentlig del av den",
        f"lån, borgen eller pant över {BLANK} kr",
        "avtal mellan bolaget och en part, eller någon som står en part nära",
        "tillsättning eller entledigande av verkställande direktör",
        "köp eller start av andra bolag",
        "likvidation, fusion eller delning av bolaget",
      ]
    ),
    heading("6. Överlåtelse av aktier"),
    paragraph(
      "En part som vill sälja aktier ska först skriftligt erbjuda de andra parterna att köpa dem (förköp). "
      + f"De andra parterna har {BLANK} dagar på sig att svara. Vill flera köpa delas aktierna i förhållande till deras innehav."
    ),
    paragraph(
      f"Priset är marknadsvärdet. Kommer parterna inte överens om priset inom {BLANK} dagar bestäms det av en oberoende värderare "
      + "som parterna utser tillsammans. Kostnaden för värderingen delas lika mellan säljaren och köparna."
    ),
    paragraph(
      f"Köper de andra parterna inte alla aktier får säljaren sälja dem till någon annan inom {BLANK} månader, "
      + "till ett pris och på villkor som inte är bättre för köparen än i erbjudandet. Den som köper ska först gå in i det här avtalet."
    ),
    paragraph(
      "Går aktier över till någon annan på annat sätt än genom försäljning, till exempel genom gåva, arv eller bodelning, "
      + "ska den nya ägaren erbjuda de andra parterna att köpa aktierna enligt samma regler (hembud)."
    ),
    heading("7. Om en part slutar arbeta i bolaget"),
    paragraph(
      "Om en part som arbetar i bolaget slutar har de andra parterna rätt att köpa den partens aktier. "
      + f"Rätten ska användas inom {BLANK} dagar från att parten slutade."
    ),
    paragraph(f"Slutar parten efter minst {BLANK} månader, eller på grund av sjukdom eller dödsfall, är priset marknadsvärdet (good leaver)."),
    paragraph(
      f"Slutar parten på egen begäran inom {BLANK} månader, eller för att parten allvarligt har brutit mot det här avtalet "
      + f"eller sitt anställningsavtal, är priset det lägsta av marknadsvärdet och {BLANK} (bad leaver)."
    ),
    heading("8. Konkurrens och sekretess"),
    paragraph(
      f"Så länge en part äger aktier i bolaget, och {BLANK} månader efter det, får parten inte driva eller arbeta i en verksamhet "
      + "som konkurrerar med bolaget utan de andra parternas skriftliga samtycke."
    ),
    paragraph("Parterna ska hålla bolagets affärshemligheter och innehållet i det här avtalet hemliga, även efter att avtalet har upphört att gälla för dem."),
    heading("9. Oenighet"),
    paragraph(
      "Kan parterna inte enas i en fråga som kräver enighet, eller kan styrelsen inte fatta ett beslut som bolaget behöver (dödläge), "
      + f"ska parterna först förhandla i god tro under {BLANK} dagar."
    ),
    paragraph(
      "Löser förhandlingen inte frågan ska parterna försöka lösa den genom medling, med en medlare som de utser tillsammans. "
      + "Kostnaden för medlingen delas lika."
    ),
    heading("10. Avtalets giltighet"),
    paragraph(
      "Avtalet gäller från att alla parter har skrivit under och så länge en part äger aktier i bolaget. "
      + "För en part som inte längre äger aktier upphör avtalet, utom punkt 8 om konkurrens och sekretess."
    ),
    heading("11. Ändringar"),
    paragraph("Ändringar och tillägg till avtalet ska vara skriftliga och undertecknade av alla parter."),
    heading("12. Tvist"),
    paragraph(f"Tvister om avtalet avgörs av allmän domstol, med {BLANK} tingsrätt som första instans. Svensk lag gäller för avtalet."),
    heading("13. Underskrifter"),
    paragraph(f"Avtalet har upprättats i {BLANK} likalydande exemplar, ett för varje part."),
    fields(("Ort", BLANK), ("Datum", BLANK)),
    {"kind": "signatures", "people": _party_signatures(a) or [{"name": BLANK, "caption": "Part"}]},
  ]
  return {"slug": "aktieagaravtal", "title": "Aktieägaravtal", "subtitle": f"{name}, {ctx['today']}", "blocks": blocks, "footer": AKTIEAGARAVTAL_FOOTER}
