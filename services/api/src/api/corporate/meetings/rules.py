"""The rules of a meeting that need no database (port of src/lib/bolaget/meetings/rules.ts): who signs the minutes, when a justerare is
needed, what an adopted election changes in the roles, which deadlines a meeting raises and the warnings a person should see.

Law (ABL 2005:551 as of SFS 2026:783, read 2026-10-28/29):
  - 7:48: the protokollförare signs; the chair (unless the chair kept the minutes) and at least one justerare elected by the stämma
    justerar; no justerare is needed when the chair and the protokollförare together represent every share. The röstlängd is in or
    attached to the minutes.
  - 7:49: the minutes are available to the shareholders within two weeks.
  - 7:18-20: kallelse to an årsstämma (and an extra stämma that amends the bolagsordning) six to four weeks before; another extra stämma
    six to two weeks before; the bolagsordning may allow a shorter time.
  - 8:24: board minutes signed by the protokollförare, justerade by the chair (unless the chair kept them) and, when the board has several
    members, by a member the board chooses. 8:26: kept in numerical order.
  - 8:8, 9:8: the stämma elects the board and the revisor. 8:43-44: a change is reported to Bolagsverket at once; 8:13: a board change
    takes effect when the notice reaches Bolagsverket.
  - Per capsulam: ABL has no rule for a stämma decision without a meeting (7:1, decisions are made at a stämma; 7:4 a is postal voting).
    Bolagsverket accepts a decision every shareholder signed; this module asks for every shareholder's (or every board member's)
    signature and warns.

Where the law is uncertain the rule warns rather than blocks."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, Literal, TypedDict, cast

from api.common.dates import add_days_iso
from api.common.zod import js_trim
from api.corporate.capital.values import warning
from api.corporate.meetings import payloads
from api.corporate.meetings.payloads import AUDITOR_ELECTION_ROLES, BOARD_ELECTION_ROLES
from api.corporate.meetings.types import MEETING_KIND_LABELS_SV, Attendee, DecisionKind, DecisionOutcome, MeetingKind, MeetingOrgan, MeetingStatus, VotingList
from api.corporate.roles import active_on
from api.corporate.types import BOARD_MEMBER_ROLES, ROLE_LABELS_SV, CompanyRoleKind, PartyKind
from api.money import Number, round_ore, to_double

VERKSAMT_URL: Final = "https://verksamt.se"


class MeetingShape(TypedDict):
  id: str
  kind: MeetingKind
  organ: MeetingOrgan
  status: MeetingStatus
  meeting_date: str
  held_at: str | None
  chair_party_id: str | None
  secretary_party_id: str | None
  adjuster_party_ids: list[str]
  kallelse_date: str | None
  attendees: list[Attendee]
  voting_list: VotingList | dict[str, Any]


class DecisionShape(TypedDict):
  id: str
  kind: DecisionKind
  outcome: DecisionOutcome
  payload: dict[str, Any]


class RoleShape(TypedDict):
  id: str
  party_id: str
  role: CompanyRoleKind
  valid_from: str | None
  valid_to: str | None
  # The person's name, to match an election by name when it names no party.
  name: str | None


def is_stamma(kind: MeetingKind) -> bool:
  return kind in ("arsstamma", "extra_stamma")


def voting_list_of(meeting: Mapping[str, Any]) -> VotingList | None:
  """The röstlängd, or None when the meeting has none (a board meeting)."""
  voting_list = meeting["voting_list"] or {}
  return cast(VotingList, voting_list) if isinstance(voting_list.get("holders"), list) else None


def held_during(row: Mapping[str, Any], from_: str, to: str) -> bool:
  """Whether the role overlaps the period [from_, to]."""
  return (row["valid_from"] is None or row["valid_from"] <= to) and (row["valid_to"] is None or row["valid_to"] >= from_)


# -- Justerare and signers --

type JusterareState = Literal[
  "named",
  "not_needed_holds_all_shares",
  "not_needed_single_member_board",
  "covered_by_board_signatures",
  "missing",
  "not_applicable",
]


def justerare_state(meeting: MeetingShape, board_size: int) -> JusterareState:
  """Whether the minutes have the justering the law asks for. A stämma needs one unless the chair and the protokollförare together hold
  every share (ABL 7:48; a one-owner company). A board needs a member to justera when it has several (8:24); here every board member
  present signs, which covers it."""
  if meeting["kind"] == "per_capsulam":
    return "not_applicable"
  if meeting["adjuster_party_ids"]:
    return "named"
  officers = {meeting["chair_party_id"], meeting["secretary_party_id"]} - {None}
  if is_stamma(meeting["kind"]):
    voting_list = voting_list_of(meeting)
    if voting_list and voting_list["total_shares"] > 0:
      held = sum(h["shares"] for h in voting_list["holders"] if h["party_id"] in officers)
      if held >= voting_list["total_shares"]:
        return "not_needed_holds_all_shares"
    return "missing"
  if board_size <= 1:
    return "not_needed_single_member_board"
  other_member = any(a["present"] and a["party_id"] and a["party_id"] not in officers and a["capacity"] == "styrelseledamot" for a in meeting["attendees"])
  return "covered_by_board_signatures" if other_member else "missing"


class SignerSlot(TypedDict):
  party_id: str
  role_label: str


def minutes_signers(meeting: MeetingShape, board_in_office: Iterable[Mapping[str, Any]]) -> list[SignerSlot]:
  """Who signs the minutes, each once; `board_in_office`: {party_id, role} of each role in office.
  - a stämma: the protokollförare, the chair and each justerare (7:48);
  - a board meeting: the protokollförare, the chair, each justerare and every board member present (8:24, the conservative reading);
  - per capsulam: every shareholder in the röstlängd (a stämma decision) or every board member in office (a board decision)."""
  slots: dict[str, list[str]] = {}

  def add(party_id: str | None, label: str) -> None:
    if party_id and label not in slots.setdefault(party_id, []):
      slots[party_id].append(label)

  if meeting["kind"] == "per_capsulam":
    if meeting["organ"] == "bolagsstamma":
      voting_list = voting_list_of(meeting)
      for h in voting_list["holders"] if voting_list else []:
        add(h["party_id"], "Aktieägare")
    else:
      for r in board_in_office:
        if r["role"] in BOARD_MEMBER_ROLES:
          add(r["party_id"], ROLE_LABELS_SV[r["role"]])
  else:
    add(meeting["secretary_party_id"], "Protokollförare")
    add(meeting["chair_party_id"], "Ordförande")
    for party_id in meeting["adjuster_party_ids"]:
      add(party_id, "Justerare")
    if meeting["organ"] == "styrelse":
      for a in meeting["attendees"]:
        if a["present"] and a["capacity"] == "styrelseledamot":
          add(a["party_id"], "Styrelseledamot")
  return [{"party_id": party_id, "role_label": " och ".join(labels)} for party_id, labels in slots.items()]


# -- Role effects of elections --


class RoleEffect(TypedDict):
  action: Literal["add", "end", "keep"]
  decision_id: str
  role: CompanyRoleKind
  party_id: str | None
  name: str
  kind: PartyKind
  org_number: str | None
  # add: the first day; end: the last day.
  date: str
  company_role_id: str | None


def _same_name(a: str | None, b: str | None) -> bool:
  return bool(a and b and js_trim(a).lower() == js_trim(b).lower())


def _replace_holders(
  decision_id: str, scope: Sequence[CompanyRoleKind], elected: Sequence[Mapping[str, Any]], active: Sequence[RoleShape], meeting_date: str
) -> list[RoleEffect]:
  """One adopted election: the elected {party_id, name, role, kind, org_number} instead of everyone who holds a role in `scope`."""
  effects: list[RoleEffect] = []
  last_day = add_days_iso(meeting_date, -1)
  matched: set[str] = set()
  for e in elected:
    party_id = e.get("party_id")
    holder = next(
      (
        r for r in active if r["role"] == e["role"] and r["id"] not in matched and (r["party_id"] == party_id if party_id else _same_name(r["name"], e["name"]))
      ),
      None,
    )
    if holder:
      matched.add(holder["id"])
    effects.append(
      {
        "action": "keep" if holder else "add",
        "decision_id": decision_id,
        "role": e["role"],
        "party_id": holder["party_id"] if holder else party_id,
        "name": e["name"],
        "kind": e.get("kind", "person"),
        "org_number": e.get("org_number"),
        "date": meeting_date,
        "company_role_id": holder["id"] if holder else None,
      }
    )
  for r in active:
    if r["role"] not in scope or r["id"] in matched:
      continue
    effects.append(
      {
        "action": "end",
        "decision_id": decision_id,
        "role": r["role"],
        "party_id": r["party_id"],
        "name": r["name"] or "",
        "kind": "person",
        "org_number": None,
        "date": max(r["valid_from"] or "", last_day),
        "company_role_id": r["id"],
      }
    )
  return effects


def plan_role_effects(decisions: Sequence[DecisionShape], roles: Sequence[RoleShape], meeting_date: str) -> list[RoleEffect]:
  """What adopted elections change in the roles on the meeting day: who is added from that day, whose role ends the day before, and who
  simply continues (re-elected). A rejected or tabled election changes nothing. A board election replaces the board (ledamöter,
  ordförande, suppleanter); an auditor election replaces the revisorer."""
  effects: list[RoleEffect] = []
  active = [r for r in roles if active_on(r, meeting_date)]
  for d in decisions:
    if d["outcome"] != "bifallen" or d["kind"] not in ("val_styrelse", "val_revisor"):
      continue
    parsed = payloads.parse_decision_payload(d["kind"], d["payload"])
    if not parsed.ok:
      continue
    if d["kind"] == "val_styrelse":
      effects += _replace_holders(d["id"], BOARD_ELECTION_ROLES, parsed.payload["members"], active, meeting_date)
    else:
      effects += _replace_holders(d["id"], AUDITOR_ELECTION_ROLES, parsed.payload["auditors"], active, meeting_date)
  return effects


def changing_effects(effects: Sequence[RoleEffect]) -> list[RoleEffect]:
  """The effects that change something (an add or an end)."""
  return [e for e in effects if e["action"] != "keep"]


class BoardAfter(TypedDict):
  members: int
  suppleants: int


def board_after_election(effects: Sequence[RoleEffect]) -> BoardAfter | None:
  """Board size after the adopted elections take effect (None when nothing is elected)."""
  board = [e for e in effects if e["action"] != "end" and e["role"] in BOARD_ELECTION_ROLES]
  if not board:
    return None
  members = {e["party_id"] if e["party_id"] is not None else e["name"].lower() for e in board if e["role"] != "styrelsesuppleant"}
  return {"members": len(members), "suppleants": sum(e["role"] == "styrelsesuppleant" for e in board)}


# -- Deadlines --


@dataclass(frozen=True, slots=True)
class MeetingDeadlineDraft:
  key: Literal["kallelse", "handlingar", "protokoll", "bolagsverket"]
  title: str
  due_on: str
  priority: Literal["critical", "important", "normal"]
  notes: str


class KallelseWindow(TypedDict):
  earliest: str
  latest: str
  weeks: int


def kallelse_window(kind: MeetingKind, meeting_date: str, *, amends_bolagsordning: bool) -> KallelseWindow:
  """The kallelse window: earliest and latest day to send it (ABL 7:18-20)."""
  weeks = 4 if kind == "arsstamma" or amends_bolagsordning else 2
  return {"earliest": add_days_iso(meeting_date, -42), "latest": add_days_iso(meeting_date, -weeks * 7), "weeks": weeks}


def amends_articles(decisions: Iterable[Mapping[str, Any]]) -> bool:
  """Whether the meeting adopted a changed bolagsordning."""
  return any(d["kind"] == "andrad_bolagsordning" and d["outcome"] == "bifallen" for d in decisions)


def meeting_deadlines(meeting: MeetingShape, decisions: Sequence[Mapping[str, Any]], today: str, *, roles_changed: bool) -> list[MeetingDeadlineDraft]:
  """The deadlines a meeting raises, keyed so a later sync updates or removes them (deadlines.source_key bolaget:meeting:<id>:<key>):
  - kallelse: a planned stämma whose kallelse is not recorded;
  - handlingar: the årsredovisning and the board's proposals available two weeks before an årsstämma (7:25, 18:7);
  - protokoll: the minutes of a stämma available within two weeks (7:49);
  - bolagsverket: a held meeting that changed the board, the revisor or the bolagsordning, reported at once (8:44, 3:4-5), at verksamt.se."""
  out: list[MeetingDeadlineDraft] = []
  kind, day = meeting["kind"], meeting["meeting_date"]
  planned = meeting["status"] == "draft" and day > today
  amends_bolagsordning = amends_articles(decisions)

  if is_stamma(kind) and planned and not meeting["kallelse_date"]:
    window = kallelse_window(kind, day, amends_bolagsordning=amends_bolagsordning)
    out.append(
      MeetingDeadlineDraft(
        key="kallelse",
        title="Kallelse till årsstämman" if kind == "arsstamma" else "Kallelse till extra bolagsstämma",
        due_on=window["latest"],
        priority="important",
        notes=f"Stämman hålls {day}. Kallelsen skickas tidigast {window['earliest']} och senast {window['latest']} "
        + "(7 kap. 18-20 §§ aktiebolagslagen; bolagsordningen kan medge kortare tid och anger hur kallelse sker). "
        + "Kallelsen anger tid, plats och en numrerad dagordning. Anteckna kallelsedagen på mötet när den är skickad.",
      )
    )

  if kind == "arsstamma" and planned:
    out.append(
      MeetingDeadlineDraft(
        key="handlingar",
        title="Årsredovisning och förslag tillgängliga för aktieägarna",
        due_on=add_days_iso(day, -14),
        priority="important",
        notes=f"Senast två veckor före årsstämman {day} ska årsredovisningen, revisionsberättelsen om bolaget har revisor, "
        + "och styrelsens förslag till vinstdisposition hållas tillgängliga för aktieägarna (7 kap. 25 § och 18 kap. 7 § aktiebolagslagen).",
      )
    )

  if is_stamma(kind) and meeting["status"] != "signed":
    out.append(
      MeetingDeadlineDraft(
        key="protokoll",
        title=f"Protokoll från {MEETING_KIND_LABELS_SV[kind].lower()} tillgängligt",
        due_on=add_days_iso(day, 14),
        priority="important",
        notes="Senast två veckor efter stämman ska protokollet hållas tillgängligt hos bolaget för aktieägarna, "
        + "och en kopia sändas till den aktieägare som begär det (7 kap. 49 § aktiebolagslagen).",
      )
    )

  if meeting["status"] != "draft" and (roles_changed or amends_bolagsordning):
    what = " och ".join(name for name, changed in (("styrelsen eller revisorn", roles_changed), ("bolagsordningen", amends_bolagsordning)) if changed)
    out.append(
      MeetingDeadlineDraft(
        key="bolagsverket",
        title="Anmäl ändringen till Bolagsverket",
        due_on=max((meeting["held_at"] or day)[:10], day),
        priority="critical",
        notes=f"{MEETING_KIND_LABELS_SV[kind]} {day} ändrade {what}. Ändringen anmäls genast till Bolagsverket "
        + "(8 kap. 43-44 §§ aktiebolagslagen; en ändrad bolagsordning 3 kap. 4-5 §§). En ändring i styrelsen gäller först när anmälan "
        + f"har kommit in till Bolagsverket (8 kap. 13 §). Anmälan görs i Bolagsverkets e-tjänst, som nås via {VERKSAMT_URL}.",
      )
    )
  return out


# -- Warnings --


class DividendPerShare(TypedDict):
  per_share: Decimal
  exact: bool


def dividend_per_share(total: Number, shares: int) -> DividendPerShare:
  """The amount per share (ABL 18:3), rounded to öre, and whether it divides the total exactly."""
  if shares <= 0:
    return {"per_share": Decimal(0), "exact": total == 0}
  per_share = round_ore(to_double(total) / shares)
  return {"per_share": per_share, "exact": round_ore(to_double(per_share) * shares) == round_ore(total)}


_STAMMA_DECISIONS: Final = frozenset({"val_styrelse", "val_revisor", "andrad_bolagsordning", "ansvarsfrihet", "faststallande_rr_br", "resultatdisposition"})


def _justerare_missing(kind: MeetingKind) -> dict[str, str]:
  if is_stamma(kind):
    return warning(
      "JUSTERARE_MISSING",
      "Ingen justerare är vald. Det behövs en utom när ordföranden och protokollföraren tillsammans företräder samtliga aktier "
      + "(7 kap. 48 § aktiebolagslagen).",
      "No adjuster (justerare) is chosen. One is needed unless the chair and the secretary together represent every share (ABL 7:48).",
    )
  return warning(
    "JUSTERARE_MISSING",
    "Ingen ledamot justerar protokollet. När styrelsen har flera ledamöter justerar även en ledamot som styrelsen utser " + "(8 kap. 24 § aktiebolagslagen).",
    "No board member adjusts the minutes. A board with several members has one member it chooses adjust them too (ABL 8:24).",
  )


def _dividend_warnings(payload: Mapping[str, Any]) -> list[dict[str, str]]:
  parsed = payloads.parse_decision_payload("utdelning", payload)
  if not parsed.ok:
    return []
  terms = parsed.payload
  out: list[dict[str, str]] = []
  if not terms.get("payment_date"):
    out.append(
      warning(
        "DIVIDEND_PAYMENT_DATE_MISSING",
        "Utdelningsbeslutet saknar betalningsdag. Beslutet anger belopp per aktie och, för ett bolag som inte är avstämningsbolag, "
        + "en betalningsdag (18 kap. 3 § aktiebolagslagen).",
        "The dividend decision has no payment date. It states the amount per share and, outside an avstämningsbolag, a payment date (ABL 18:3).",
      )
    )
  if round_ore(to_double(terms["amount_per_share"]) * terms["share_count"]) != round_ore(terms["total_amount"]):
    out.append(
      warning(
        "DIVIDEND_TOTAL_MISMATCH",
        "Belopp per aktie gånger antal aktier blir inte totalbeloppet. Kontrollera utdelningen.",
        "Amount per share times the number of shares is not the total. Check the dividend.",
      )
    )
  return out


def meeting_warnings(meeting: MeetingShape, decisions: Sequence[Mapping[str, Any]], *, board_size: int, board_after: BoardAfter | None) -> list[dict[str, str]]:
  """What a person should check before the minutes are signed, each {code, message_sv, message_en} once. Never blocks: where the law is
  unclear or the facts are outside the register, it says so."""
  out: list[dict[str, str]] = []
  kind = meeting["kind"]
  if justerare_state(meeting, board_size) == "missing":
    out.append(_justerare_missing(kind))
  if kind != "per_capsulam" and not meeting["secretary_party_id"]:
    out.append(
      warning(
        "SECRETARY_MISSING",
        "Ingen protokollförare är angiven. Protokollet undertecknas av protokollföraren.",
        "No secretary is named. The minutes are signed by the secretary.",
      )
    )
  if kind == "per_capsulam" and meeting["organ"] == "bolagsstamma":
    out.append(
      warning(
        "PER_CAPSULAM_ALL_SHAREHOLDERS",
        "Aktiebolagslagen har ingen regel om stämmobeslut utan sammanträde. Bolagsverket godtar i praxis ett beslut som samtliga aktieägare "
        + "har skrivit under, med datum och röstlängd. Alla aktieägare i röstlängden blir undertecknare.",
        "The Companies Act has no rule for a shareholder decision without a meeting. Bolagsverket accepts in practice a decision every "
        + "shareholder signed, with date and voting list. Every shareholder in the voting list signs.",
      )
    )
  voting_list = voting_list_of(meeting)
  if is_stamma(kind) and not (voting_list and voting_list["holders"]):
    out.append(
      warning(
        "VOTING_LIST_EMPTY",
        "Röstlängden är tom: aktieboken har inga aktieägare per stämmodagen.",
        "The voting list is empty: the share register has no holders on the meeting day.",
      )
    )
  for d in decisions:
    if d["outcome"] != "bifallen":
      continue
    if d["kind"] == "utdelning":
      out += _dividend_warnings(d["payload"])
    if d["kind"] in _STAMMA_DECISIONS and meeting["organ"] == "styrelse":
      out.append(
        warning(
          "STAMMA_DECISION_AT_BOARD",
          "Beslutet fattas av bolagsstämman, inte av styrelsen (7 kap. 11 §, 8 kap. 8 § och 9 kap. 8 § aktiebolagslagen). Kontrollera mötestypen.",
          "This decision is the shareholders' meeting's, not the board's (ABL 7:11, 8:8, 9:8). Check the meeting type.",
        )
      )
  if board_after and 0 < board_after["members"] < 3 and board_after["suppleants"] == 0:
    out.append(
      warning(
        "BOARD_NEEDS_SUPPLEANT",
        "En styrelse med färre än tre ledamöter ska ha minst en suppleant (8 kap. 3 § aktiebolagslagen).",
        "A board with fewer than three members needs at least one deputy (ABL 8:3).",
      )
    )
  once: dict[str, dict[str, str]] = {}
  for w in out:
    once.setdefault(w["code"], w)
  return list(once.values())
