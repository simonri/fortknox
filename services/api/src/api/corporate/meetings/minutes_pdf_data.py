"""What the minutes (protokoll) say, built from the meeting view (port of src/lib/bolaget/meetings/minutes-pdf-data.ts). Pure, so the
content is tested without rendering. Swedish only.

A stämma's minutes state the date and place (or that it was digital), the decisions and, for each vote, the result; the röstlängd is
attached as bilaga 1 (ABL 7:48), and the aktiebok as of the meeting day as bilaga 2 (7:28: available at the stämma). Board minutes state
the decisions and any reservation (8:24) and carry their number (8:26). Signature lines for every signer (the view's `signers`)."""

from collections.abc import Mapping
from typing import Any, TypedDict

from api.common.invariants.org_number import format_org_number_display
from api.corporate.meetings.minutes_text import format_int, join_names
from api.corporate.meetings.rules import is_stamma
from api.corporate.meetings.types import CAPACITY_LABELS_SV, MEETING_KIND_LABELS_SV
from api.corporate.pdf_data import PdfCompany


class MinutesMeta(TypedDict):
  label: str
  value: str


class MinutesParagraph(TypedDict):
  number: int
  title: str
  text: str
  votes: str | None
  reservations: str | None


class MinutesSigner(TypedDict):
  name: str
  role_label: str


class MinutesVotingRow(TypedDict):
  name: str
  shares: str
  votes: str
  present: str
  proxy: str


class MinutesVotingList(TypedDict):
  as_of: str
  total_shares: str
  total_votes: str
  present_shares: str
  present_votes: str
  rows: list[MinutesVotingRow]


class MinutesPdfData(TypedDict):
  company: PdfCompany
  company_line: str
  heading: str
  title: str
  intro: str | None
  meta: list[MinutesMeta]
  present: list[str]
  absent: list[str]
  paragraphs: list[MinutesParagraph]
  signers: list[MinutesSigner]
  closing: str | None
  voting_list: MinutesVotingList | None
  aktiebok_appendix: bool
  generated_at: str


_OUTCOMES = {"bifallen": "bifölls", "avslagen": "avslogs"}


def _votes_line(decision: Mapping[str, Any]) -> str | None:
  counted = ((decision["votes_for"], "röster för"), (decision["votes_against"], "emot"), (decision["votes_abstained"], "avstod"))
  parts = [f"{format_int(votes)} {label}" for votes, label in counted if votes is not None]
  if not parts:
    return None
  return f"Omröstning: {', '.join(parts)}. Förslaget {_OUTCOMES.get(decision['outcome'], 'bordlades')}."


def _meta(view: Mapping[str, Any], *, per_capsulam: bool) -> list[MinutesMeta]:
  day = view["meeting_date"]
  meta: list[MinutesMeta] = [{"label": "Datum", "value": f"{day} kl. {view['meeting_time']}" if view["meeting_time"] else day}]
  place = view["place"]
  if not per_capsulam:
    digital = f"Digitalt ({place})" if place else "Digitalt"
    meta.append({"label": "Plats", "value": digital if view["is_digital"] else place or ""})
    if view["chair"]:
      meta.append({"label": "Ordförande", "value": view["chair"]["name"]})
    if view["secretary"]:
      meta.append({"label": "Protokollförare", "value": view["secretary"]["name"]})
  if view["adjusters"]:
    meta.append({"label": "Justerare", "value": join_names([a["name"] for a in view["adjusters"]])})
  return meta


def _intro(organ: str) -> str:
  if organ == "styrelse":
    return "Samtliga styrelseledamöter har utan sammanträde fattat följande beslut, som de bekräftar genom att skriva under."
  return "Samtliga aktieägare har utan sammanträde fattat följande beslut, som de bekräftar genom att skriva under. Röstlängden är bilaga 1."


def build_minutes_pdf_data(view: Mapping[str, Any], company: PdfCompany, generated_at: str) -> MinutesPdfData:
  """`view`: the meeting as get_meeting_view answers it."""
  name, kind = company["name"], view["kind"]
  stamma, per_capsulam = is_stamma(kind), kind == "per_capsulam"
  voting_list = view["voting_list"]
  counted = view["present"] or {"holders": 0, "shares": 0, "votes": 0}
  present: list[str] = []
  absent: list[str] = []
  if stamma and voting_list:
    present.append(
      f"Aktieägare enligt röstlängd, bilaga 1: {format_int(counted['holders'])} av {format_int(len(voting_list['holders']))}, "
      + f"företrädande {format_int(counted['shares'])} av {format_int(voting_list['total_shares'])} aktier och {format_int(counted['votes'])} röster."
    )
  for a in view["attendees"]:
    (present if a["present"] else absent).append(f"{a['name']}, {CAPACITY_LABELS_SV[a['capacity']].lower()}")

  if per_capsulam:
    heading = f"Beslut fattade per capsulam av {'styrelsen' if view['organ'] == 'styrelse' else 'aktieägarna'} i {name}"
  else:
    heading = f"Protokoll fört vid {MEETING_KIND_LABELS_SV[kind].lower()} i {name}"
  number = view["sequence_number"]
  return {
    "company": company,
    "company_line": f"{name}, {format_org_number_display(company['org_number'])}" if company["org_number"] else name,
    "heading": heading,
    "title": f"Protokoll nr {number}" if number else "Beslut per capsulam" if per_capsulam else "Protokoll",
    "intro": _intro(view["organ"]) if per_capsulam else None,
    "meta": _meta(view, per_capsulam=per_capsulam),
    "present": present,
    "absent": absent,
    "paragraphs": [
      {
        "number": d["item_number"],
        "title": d["title"],
        "text": d["text_rendered"],
        "votes": _votes_line(d),
        "reservations": f"Reservation: {d['reservations']}" if d["reservations"] else None,
      }
      for d in view["decisions"]
    ],
    "signers": [{"name": s["name"], "role_label": s["role_label"]} for s in view["signers"]],
    "closing": None if per_capsulam else "Vid protokollet",
    "voting_list": {
      "as_of": voting_list["as_of"],
      "total_shares": format_int(voting_list["total_shares"]),
      "total_votes": format_int(voting_list["total_votes"]),
      "present_shares": format_int(counted["shares"]),
      "present_votes": format_int(counted["votes"]),
      "rows": [
        {
          "name": h["name"],
          "shares": format_int(h["shares"]),
          "votes": format_int(h["votes"]),
          "present": "Ja" if h["present"] else "Nej",
          "proxy": h["proxy_name"] or "",
        }
        for h in voting_list["holders"]
      ],
    }
    if voting_list
    else None,
    "aktiebok_appendix": stamma,
    "generated_at": generated_at,
  }


def minutes_filename(view: Mapping[str, Any]) -> str:
  """Protokoll_arsstamma_2027-05-10.pdf, Protokoll_styrelsemote_nr_4_2027-03-01.pdf. `view`: {kind, sequence_number, meeting_date}."""
  number = f"_nr_{view['sequence_number']}" if view["sequence_number"] else ""
  return f"Protokoll_{view['kind']}{number}_{view['meeting_date']}.pdf"
