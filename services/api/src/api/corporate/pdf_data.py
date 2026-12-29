"""What the aktiebok printout, the per-holder extract and the aktiebrev say, built from the register (port of src/lib/bolaget/pdf-data.ts).
Pure, so the content is tested without rendering.

The aktiebok printout (ABL 5:10, 7:28) lists every share in numerical order with its holder, identity, postal address, class, aktiebrev and
notes (5:5), states the förbehåll per class, notes the board's and the VD's own holdings (8:45), and appends the dated history of entries
(5:9). An aktiebrev (6:2) names the company, the holder, the share numbers, the class, the förbehåll and the issue date, with the board's
names under it (6:3 allows printed signatures)."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Final, Literal, TypedDict

from api.common.format import intl_decimal
from api.common.invariants.org_number import format_org_number_display
from api.common.js_regex import js_re
from api.common.pdf.number_text import pdf_amount, pdf_number_text
from api.common.zod import js_trim
from api.corporate.people import identity_text
from api.corporate.register_state import ReplayResult, ShareAnnotation, voided_event_ids
from api.corporate.types import (
  BOARD_MEMBER_ROLES,
  FORBEHALL_KEYS,
  FORBEHALL_LABELS_SV,
  HOLDINGS_FLAG_ROLES,
  ROLE_LABELS_SV,
  SHARE_EVENT_LABELS_SV,
  TRANSFER_REASON_LABELS_SV,
  RegisterParty,
  ShareClass,
)
from api.money import Number

_FINAL_PERIOD = js_re(r"\.\s*$")
_PUBLIC_NAME = js_re(r"\(publ\)|(^|\s)publikt(\s|$)", "i")
_UNKNOWN: Final = "okänd"


class PdfCompany(TypedDict):
  """The company as a Bolaget document prints it."""

  name: str
  org_number: str | None


class ClassTerms(TypedDict):
  code: str
  name: str | None
  votes_per_share: Decimal
  forbehall: list[str]
  forbehall_text: str | None
  bolagsordning_reference: str | None


class AktiebokRow(TypedDict):
  party_id: str
  range_start: int
  range_end: int
  count: int
  class_code: str
  holder_name: str
  identity: str
  address: str
  aktiebrev: str | None
  notes: list[str]
  board_flag: bool


class AktiebokHolderRow(TypedDict):
  party_id: str
  name: str
  identity: str
  shares: int
  votes: Decimal
  capital_pct: Decimal
  votes_pct: Decimal
  board_flag: bool


class OfficerHolding(TypedDict):
  name: str
  roles: str
  shares: int


class AktiebokHistoryRow(TypedDict):
  event_number: int
  event_date: str
  entered_on: str
  kind_label: str
  text: str
  voided: bool


class AktiebokPdfData(TypedDict):
  company: PdfCompany
  as_of: str
  generated_at: str
  # Full personnummer printed (owner or admin); masked otherwise.
  full_identity: bool
  classes: list[ClassTerms]
  total_shares: int
  total_votes: Decimal
  rows: list[AktiebokRow]
  holders: list[AktiebokHolderRow]
  # ABL 8:45: the board members', suppleanters' and VD's own holdings, a zero included.
  officer_holdings: list[OfficerHolding]
  history: list[AktiebokHistoryRow]


class PrintedHolder(TypedDict):
  name: str
  identity: str


class ExtractHolder(PrintedHolder):
  address: str


class HolderExtractData(TypedDict):
  company: PdfCompany
  as_of: str
  generated_at: str
  holder: ExtractHolder
  shares: int
  votes: Number
  capital_pct: Number
  votes_pct: Number
  total_shares: int
  rows: list[AktiebokRow]
  history: list[AktiebokHistoryRow]


type CompanyCategory = Literal["Privat aktiebolag", "Publikt aktiebolag"]


class Signer(TypedDict):
  name: str
  role: str


class AktiebrevData(TypedDict):
  company: PdfCompany
  # Privat or publikt aktiebolag (ABL 6:2 p. 1).
  company_category: CompanyCategory
  number: str
  issued_on: str
  holder: PrintedHolder
  range_start: int
  range_end: int
  count: int
  class_code: str
  class_name: str | None
  forbehall: list[str]
  forbehall_text: str | None
  # The board on the issue date; their printed names sign (ABL 6:3).
  signers: list[Signer]


def company_line(company: PdfCompany) -> str:
  """The company line every PDF prints."""
  return f"{company['name']}, {format_org_number_display(company['org_number'])}" if company["org_number"] else company["name"]


def format_count(n: Number) -> str:
  return pdf_number_text(intl_decimal(n, maximum_fraction_digits=0))


def format_pct(n: Number) -> str:
  return pdf_number_text(intl_decimal(n, minimum_fraction_digits=2, maximum_fraction_digits=2))


def range_label(start: int | None, end: int | None) -> str:
  if start is None or end is None:
    return ""
  return format_count(start) if start == end else f"{format_count(start)}-{format_count(end)}"


def forbehall_labels(share_class: ShareClass) -> list[str]:
  flags: Mapping[str, Any] = share_class
  return [FORBEHALL_LABELS_SV[key] for key in FORBEHALL_KEYS if flags[f"forbehall_{key}"]]


def _address_text(party: RegisterParty | None) -> str:
  if party is None or party["address"] is None:
    return ""
  a = party["address"]
  town = " ".join(part for part in (a["postal_code"], a["city"]) if part)
  country = a["country"] if a["country"] != "SE" else None
  return ", ".join(part for part in (a["line1"], a["line2"], town, country) if part and js_trim(part))


def _name(parties: Mapping[str, RegisterParty], party_id: str | None) -> str:
  return parties[party_id]["name"] if party_id and party_id in parties else _UNKNOWN


def _event_text(
  e: Mapping[str, Any], parties: Mapping[str, RegisterParty], classes: Sequence[ShareClass], events_by_id: Mapping[str, Mapping[str, Any]]
) -> str:
  def class_code(share_class_id: str | None) -> str:
    return next((c["code"] for c in classes if c["id"] == share_class_id), "")

  start, end = e["range_start"], e["range_end"]
  numbers = f"aktie {range_label(start, end)}"
  count = format_count(end - start + 1 if start is not None and end is not None else 0)
  shares = f"{numbers} ({count} st{f', serie {class_code(e["share_class_id"])}' if e['share_class_id'] else ''})"
  price = f", {pdf_amount(e['price_total'])} kr" if e["price_total"] is not None else ""
  registered = f". Registrerad hos Bolagsverket {e['registered_on']}" if e["registered_on"] else ""
  giver, receiver, counterparty = (_name(parties, e[key]) for key in ("from_party_id", "to_party_id", "counterparty_party_id"))
  ratio = "?" if e["ratio"] is None else e["ratio"]
  match e["kind"]:
    case "bildande" | "nyemission" | "fondemission" as kind:
      return f"{SHARE_EVENT_LABELS_SV[kind]}: {shares} till {receiver}{price}{registered}"
    case "ingaende":
      # A holding as it stood on the entry's day, carried over from the register the company kept before.
      return f"Ingående innehav: {shares} hos {receiver}, överfört från bolagets tidigare aktiebok"
    case "overlatelse":
      reason = TRANSFER_REASON_LABELS_SV[e["transfer_reason"]].lower() if e["transfer_reason"] else "grund saknas"
      return f"Överlåtelse ({reason}): {shares} från {giver} till {receiver}{price}"
    case "indragning":
      return f"Indragning: {shares} hos {giver}{price}{registered}"
    case "omvandling":
      return f"Omvandling: {shares} hos {giver} till serie {class_code(e['to_share_class_id'])}"
    case "split":
      return f"Split: varje aktie delas i {ratio}{registered}"
    case "sammanlaggning":
      return f"Sammanläggning: {ratio} aktier blir en{registered}"
    case "aktiebrev":
      return f"Aktiebrev nr {e['aktiebrev_number'] or ''} {'makulerat' if e['aktiebrev_action'] == 'returned' else 'utfärdat'} för {numbers}"
    case "pant":
      if e["note_status"] == "closed":
        return f"Pantsättningen till {counterparty} upphör för {numbers}"
      return f"Pantsättning till {counterparty} av {numbers}"
    case "nyttjanderatt":
      if e["note_status"] == "closed":
        return f"Nyttjanderätten för {counterparty} upphör för {numbers}"
      return f"Nyttjanderätt för {counterparty} till {numbers}"
    case "rattelse":
      target = events_by_id.get(e["corrects_event_id"] or "")
      return f"Rättelse av anteckning nr {target['event_number'] if target else '?'}"
    case _:
      return "Anteckning"


def describe_event(
  event: Mapping[str, Any], parties: Mapping[str, RegisterParty], classes: Sequence[ShareClass], events_by_id: Mapping[str, Mapping[str, Any]]
) -> str:
  """One aktiebok entry as a Swedish sentence."""
  # An entry made once the register is in use carries the day it was made; the day of the event is said in its text.
  occurred = f"Händelsens dag {event['occurred_on']}" if event.get("occurred_on") else ""
  note = event["note"] or ""
  if event["kind"] == "anteckning":
    return f"Anteckning: {_FINAL_PERIOD.sub('', note)}. {occurred}" if occurred else f"Anteckning: {note}"
  return ". ".join(part for part in (_event_text(event, parties, classes, events_by_id), occurred, note) if part)


def _rows_with_notes(replay: ReplayResult) -> list[tuple[str, str, int, int, list[ShareAnnotation]]]:
  """The holdings split at every note boundary, so each printed row carries its own notes: (party, class, first, last, notes)."""
  out = []
  for r in replay["ranges"]:
    first, last = r["range_start"], r["range_end"]
    cuts = {first, last + 1}
    for n in replay["annotations"]:
      if n["range_end"] >= first and n["range_start"] <= last:
        cuts |= {max(n["range_start"], first), min(n["range_end"], last) + 1}
    points = sorted(cuts)
    for start, following in zip(points, points[1:], strict=False):
      notes = [n for n in replay["annotations"] if n["range_start"] <= start and n["range_end"] >= following - 1]
      out.append((r["party_id"], r["share_class_id"], start, following - 1, notes))
  return out


def _officers(roles: Mapping[str, Any] | None) -> dict[str, list[Mapping[str, Any]]]:
  """The roles whose own holdings the aktiebok notes, by who has them now."""
  out: dict[str, list[Mapping[str, Any]]] = {}
  for role in roles["roles"] if roles else []:
    if role["active"] and role["role"] in HOLDINGS_FLAG_ROLES:
      out.setdefault(role["party_id"], []).append(role)
  return out


def _role_name(role: Mapping[str, Any]) -> str | None:
  return role["party"]["name"] if role["party"] else None


def build_aktiebok_pdf_data(
  register: Mapping[str, Any],
  roles: Mapping[str, Any] | None,
  company: PdfCompany,
  *,
  full_personnummer: Mapping[str, str] | None = None,
  generated_at: str,
) -> AktiebokPdfData:
  """`register` is share_register.load_share_register_data's, `roles` service.load_roles'."""
  parties: Mapping[str, RegisterParty] = register["parties"]
  classes: Sequence[ShareClass] = register["classes"]
  events: Sequence[Mapping[str, Any]] = register["events"]
  summary = register["summary"]
  code_by_class = {c["id"]: c["code"] for c in classes}
  officers = _officers(roles)

  def identity(party_id: str) -> str:
    return identity_text(parties[party_id], full_personnummer) if party_id in parties else ""

  def note_text(n: ShareAnnotation) -> str:
    other = parties.get(n["counterparty_party_id"] or "")
    name = other["name"] if other else _UNKNOWN
    if n["kind"] == "pant":
      return f"Pantsatt till {name} ({n['event_date']})"
    # ABL 5:6: the holder of the right stands in the aktiebok with identity number and postal address, like the owner.
    who = ", ".join(part for part in (name, identity(other["party_id"]) if other else "", _address_text(other)) if part)
    return f"Nyttjanderätt: {who}{f'. {n["note"]}' if n['note'] else ''} ({n['event_date']})"

  rows: list[AktiebokRow] = []
  for party_id, share_class_id, start, end, notes in _rows_with_notes(register["replay"]):
    aktiebrev = next((n for n in notes if n["kind"] == "aktiebrev"), None)
    rows.append(
      {
        "party_id": party_id,
        "range_start": start,
        "range_end": end,
        "count": end - start + 1,
        "class_code": code_by_class.get(share_class_id, ""),
        "holder_name": _name(parties, party_id),
        "identity": identity(party_id),
        "address": _address_text(parties.get(party_id)),
        "aktiebrev": f"Nr {aktiebrev['aktiebrev_number']} ({aktiebrev['event_date']})" if aktiebrev else None,
        "notes": [note_text(n) for n in notes if n["kind"] != "aktiebrev"],
        "board_flag": party_id in officers,
      }
    )
  holders: list[AktiebokHolderRow] = [
    {
      "party_id": h["party_id"],
      "name": _name(parties, h["party_id"]),
      "identity": identity(h["party_id"]),
      "shares": h["shares"],
      "votes": h["votes"],
      "capital_pct": h["capital_pct"],
      "votes_pct": h["votes_pct"],
      "board_flag": h["party_id"] in officers,
    }
    for h in summary["holders"]
  ]
  shares_of = {h["party_id"]: h["shares"] for h in holders}
  officer_holdings: list[OfficerHolding] = [
    {
      "name": _role_name(own[0]) or _name(parties, party_id),
      "roles": ", ".join(dict.fromkeys(ROLE_LABELS_SV[role["role"]] for role in own)),
      "shares": shares_of.get(party_id, 0),
    }
    for party_id, own in officers.items()
  ]
  events_by_id = {e["id"]: e for e in events}
  voided = voided_event_ids(events)
  history: list[AktiebokHistoryRow] = [
    {
      "event_number": e["event_number"],
      "event_date": e["event_date"],
      "entered_on": e["created_at"][:10],
      "kind_label": SHARE_EVENT_LABELS_SV[e["kind"]],
      "text": describe_event(e, parties, classes, events_by_id),
      "voided": e["id"] in voided,
    }
    for e in events
  ]
  return {
    "company": company,
    "as_of": register["as_of"],
    "generated_at": generated_at,
    "full_identity": bool(full_personnummer),
    "classes": [
      {
        "code": c["code"],
        "name": c["name"],
        "votes_per_share": c["votes_per_share"],
        "forbehall": forbehall_labels(c),
        "forbehall_text": c["forbehall_text"],
        "bolagsordning_reference": c["bolagsordning_reference"],
      }
      for c in classes
    ],
    "total_shares": summary["total_shares"],
    "total_votes": summary["total_votes"],
    "rows": rows,
    "holders": holders,
    "officer_holdings": officer_holdings,
    "history": history,
  }


def build_holder_extract_data(
  register: Mapping[str, Any], party_id: str, company: PdfCompany, *, full_personnummer: Mapping[str, str] | None = None, generated_at: str
) -> HolderExtractData | None:
  """One holder's extract: their shares on the date and every entry that names them. None when the party is not in the register."""
  party: RegisterParty | None = register["parties"].get(party_id)
  if party is None:
    return None
  full = build_aktiebok_pdf_data(register, None, company, full_personnummer=full_personnummer, generated_at=generated_at)
  holder = next((h for h in full["holders"] if h["party_id"] == party_id), None)
  touches = {e["event_number"] for e in register["events"] if party_id in (e["from_party_id"], e["to_party_id"], e["counterparty_party_id"])}
  return {
    "company": company,
    "as_of": full["as_of"],
    "generated_at": generated_at,
    "holder": {"name": party["name"], "identity": identity_text(party, full_personnummer), "address": _address_text(party)},
    "shares": holder["shares"] if holder else 0,
    "votes": holder["votes"] if holder else 0,
    "capital_pct": holder["capital_pct"] if holder else 0,
    "votes_pct": holder["votes_pct"] if holder else 0,
    "total_shares": full["total_shares"],
    "rows": [r for r in full["rows"] if r["party_id"] == party_id],
    "history": [h for h in full["history"] if h["event_number"] in touches],
  }


def company_category(company_name: str) -> CompanyCategory:
  """The bolagskategori an aktiebrev states (ABL 6:2 p. 1). An aktiebolag is private or public (ABL 1:2), and a public one carries (publ)
  after its name unless the name itself says it is public (ABL 28:7): the name tells which."""
  return "Publikt aktiebolag" if _PUBLIC_NAME.search(company_name) else "Privat aktiebolag"


def build_aktiebrev_data(
  event: Mapping[str, Any],
  register: Mapping[str, Any],
  replay_on_issue: ReplayResult,
  roles: Mapping[str, Any] | None,
  company: PdfCompany,
  full_personnummer: Mapping[str, str] | None = None,
) -> AktiebrevData | None:
  """The aktiebrev an 'aktiebrev' issued entry stands for; None when the entry is not one or no single holder holds the shares."""
  start, end = event["range_start"], event["range_end"]
  if event["kind"] != "aktiebrev" or event["aktiebrev_action"] != "issued" or start is None or end is None:
    return None
  covering = {(r["party_id"], r["share_class_id"]) for r in replay_on_issue["ranges"] if r["range_start"] <= end and r["range_end"] >= start}
  if len(covering) != 1:
    return None
  ((party_id, share_class_id),) = covering
  share_class: ShareClass | None = next((c for c in register["classes"] if c["id"] == share_class_id), None)
  party: RegisterParty | None = register["parties"].get(party_id)
  if party is None or share_class is None:
    return None
  issued_on = event["event_date"]
  board = [
    role
    for role in (roles["roles"] if roles else [])
    if role["role"] in BOARD_MEMBER_ROLES
    and (role["valid_from"] is None or role["valid_from"] <= issued_on)
    and (role["valid_to"] is None or role["valid_to"] >= issued_on)
  ]
  return {
    "company": company,
    "company_category": company_category(company["name"]),
    "number": event["aktiebrev_number"] or "",
    "issued_on": issued_on,
    "holder": {"name": party["name"], "identity": identity_text(party, full_personnummer)},
    "range_start": start,
    "range_end": end,
    "count": end - start + 1,
    "class_code": share_class["code"],
    "class_name": share_class["name"],
    "forbehall": forbehall_labels(share_class),
    "forbehall_text": share_class["forbehall_text"],
    "signers": [{"name": _role_name(role) or _UNKNOWN, "role": ROLE_LABELS_SV[role["role"]]} for role in board],
  }
