"""The aktiebok as the board opens it when all founders have signed the deed (port of src/lib/formation/documents/aktiebok.ts): every share
by number with its owner, in numerical order (ABL 5 kap. 5 and 8 §§). One share class. Owners' postal addresses are not in the answers (the
e-service fetches them from the population register), so the column is left for the board to fill in."""

from api.corporate.formation.answers import Answers, quota_value
from api.corporate.formation.document_model import FormationDocument, fields, table
from api.corporate.formation.documents.context import DocumentContext
from api.corporate.formation.documents.facts import range_text, share_ranges
from api.corporate.formation.documents.format import (
  BLANK,
  company_name,
  company_name_with_status,
  company_org_number,
  count,
  kr,
  or_blank,
  party_id_number,
  party_name,
)

_SUBSCRIBED = "Teckning vid bildandet"


def build_aktiebok(a: Answers, ctx: DocumentContext) -> FormationDocument:
  name = company_name(a, ctx)
  opened = or_blank(ctx.get("deedDate"))
  rows = [[range_text(r), party_name(r["party"]), party_id_number(r["party"]), BLANK, count(r["count"]), opened, _SUBSCRIBED] for r in share_ranges(a)]
  return {
    "slug": "aktiebok",
    "title": "Aktiebok",
    "subtitle": company_name_with_status(a, ctx),
    "blocks": [
      fields(
        ("Företagsnamn", name if ctx.get("registration") else f"{name} (namnförslag)"),
        ("Organisationsnummer", company_org_number(ctx)),
        ("Aktiekapital", kr(a["capital"]["amount"])),
        ("Antal aktier", count(a["capital"]["shares"])),
        ("Kvotvärde", kr(quota_value(a))),
        ("Aktieslag", "Stamaktier, en röst per aktie (ett aktieslag)"),
        ("Förbehåll i bolagsordningen", "Inga"),
        ("Aktiebrev", "Inga aktiebrev har getts ut"),
        ("Aktieboken upprättad", opened),
      ),
      table(
        ["Aktienummer", "Aktieägare", "Person-/organisationsnummer", "Postadress", "Antal", "Datum", "Anteckning"],
        rows or [[BLANK, BLANK, BLANK, BLANK, BLANK, opened, _SUBSCRIBED]],
        [1.4, 2, 2, 2.2, 0.9, 1.4, 1.8],
      ),
    ],
    "footer": "Styrelsen ser till att aktieboken förs och bevaras. Aktieboken är offentlig. "
    + "Den sparas så länge bolaget finns och minst tio år efter att bolaget upplösts.",
  }
