"""A new aktiebok entry checked against the register it goes into (registerShareEvent's rules, src/lib/bolaget/share-register.ts): the
day it carries, the class, the share numbers, whether the whole history still holds with it, and what a person must judge. Pure; what
cannot be entered raises OperationRefused, or ShareRegisterError with the reason."""

from collections.abc import Mapping, Sequence
from typing import Any, Final, Literal, NoReturn, TypedDict

from api.common.zod import js_trim
from api.corporate.capital.values import refused, warning
from api.corporate.errors import OperationRefused
from api.corporate.people import PartyRef
from api.corporate.register_state import ReplayResult, ShareRegisterError, check_correction, next_free_share_number, replay_share_register
from api.corporate.types import HOLDER_KINDS, ISSUE_KINDS, RENUMBER_KINDS, SHARE_EVENT_LABELS_SV, HoldingRange, PartyKind, ShareClass, ShareEvent

# Ids of what the entry would create, while it is only checked.
NEW_TO: Final = "new:to"
NEW_COUNTERPARTY: Final = "new:counterparty"
NEW_CLASS: Final = "new:class"
_CANDIDATE: Final = "candidate"

COUNTERPARTY_KINDS: Final = ("pant", "nyttjanderatt")
CLASS_KINDS: Final = (*ISSUE_KINDS, *HOLDER_KINDS)
RECEIVER_KINDS: Final = (*ISSUE_KINDS, "overlatelse")
_RANGE_KINDS: Final = (*CLASS_KINDS, "aktiebrev", *COUNTERPARTY_KINDS)

type Warnings = list[dict[str, str]]


class RegisterSettings(TypedDict):
  is_avstamningsbolag: bool
  # When every share had been entered here; None while the register is set up.
  setup_completed_at: str | None


class MatchedParty(TypedDict):
  """Somebody given by name who was already in the registers."""

  field: Literal["to", "counterparty"]
  party_id: str
  name: str


def refuse(code: str, message_sv: str | None = None, details: Any = None) -> NoReturn:
  raise OperationRefused(refused(code, message_sv, details))


def last_event_number(events: Sequence[ShareEvent]) -> int:
  return max((e["event_number"] for e in events), default=0)


def refuse_a_stale_register(expected: int | None, last_number: int) -> None:
  if expected is not None and expected != last_number:
    refuse("SHARE_REGISTER_STALE", details={"last_event_number": last_number})


def stored_register(events: Sequence[Mapping[str, Any]], as_of: str | None = None) -> ReplayResult:
  """The register as stored: a note entry the history cannot hold is left out and named, never fatal."""
  return replay_share_register(events, as_of, notes="collect")


def given_day(input_: Mapping[str, Any], today: str) -> str:
  """The day the caller gives, today when none."""
  day: str = input_.get("event_date") or today
  if day > today:
    refuse("BOLAGET_DATES_INVALID", "En anteckning i aktieboken kan inte dateras framåt i tiden.")
  if (occurred_on := input_.get("occurred_on")) and occurred_on > day:
    refuse("BOLAGET_DATES_INVALID", "Händelsens dag kan inte vara senare än anteckningens datum.")
  return day


def entry_occurred_on(event_date: str, occurred_on: str | None) -> str | None:
  """The day of the event as an entry keeps it: only when it is earlier than the day the entry carries."""
  return occurred_on if occurred_on and occurred_on < event_date else None


def entry_days(input_: Mapping[str, Any], given: str, today: str, *, in_use: bool, warnings: Warnings) -> tuple[str, str | None]:
  """(the day the entry carries, the day of the event when that is earlier). In use, the register takes no holding carried over from an
  earlier register, and an entry carries today."""
  if not in_use:
    return given, entry_occurred_on(given, input_.get("occurred_on"))
  if input_["kind"] == "ingaende":
    refuse("SHARE_REGISTER_SETUP_COMPLETE")
  if input_.get("completes_setup"):
    refuse("SHARE_REGISTER_SETUP_COMPLETE", "Aktieboken är redan upplagd och i bruk.")
  if given < today and not input_.get("occurred_on"):
    warnings.append(
      warning(
        "SHARE_REGISTER_DATED_ENTRY_DAY",
        f"Aktieboken är i bruk: anteckningen dateras {today}, den dag den förs in. Händelsens dag {given} står i anteckningen.",
        f"The share register is in use: the entry is dated {today}, the day it is made. The day of the event, {given}, is stated in the entry.",
      )
    )
  return today, entry_occurred_on(today, input_.get("occurred_on") or given)


def _find_class(classes: Sequence[ShareClass], class_id: str | None, code: str | None) -> ShareClass | None:
  """A class by id or code; None when neither names one."""
  if class_id:
    return next((c for c in classes if c["id"] == class_id), None)
  if code:
    return next((c for c in classes if c["code"].lower() == js_trim(code).lower()), None)
  return None


class EntryClass(TypedDict):
  share_class: ShareClass | None
  # The first issue in an empty register creates class A, with one vote per share.
  creates_default: bool
  # What the entry says of the class while it is checked.
  class_id: str | None
  to_class_id: str | None


def entry_class(input_: Mapping[str, Any], classes: Sequence[ShareClass]) -> EntryClass:
  """The class the entry is about: the one named, or the only one."""
  kind = input_["kind"]
  share_class = _find_class(classes, input_.get("share_class_id"), input_.get("share_class_code"))
  creates_default = False
  if share_class is None and kind in CLASS_KINDS:
    if input_.get("share_class_id") or input_.get("share_class_code"):
      refuse("SHARE_CLASS_NOT_FOUND")
    if len(classes) == 1:
      share_class = classes[0]
    elif not classes and kind in ISSUE_KINDS:
      creates_default = True
    else:
      refuse("SHARE_CLASS_REQUIRED")
  class_id = share_class["id"] if share_class else NEW_CLASS if creates_default else None
  to_class_id: str | None = None
  if kind == "omvandling":
    to_class = _find_class(classes, input_.get("to_share_class_id"), input_.get("to_share_class_code"))
    if to_class is None:
      refuse("SHARE_CLASS_NOT_FOUND")
    to_class_id = to_class["id"]
    if to_class_id == class_id:
      refuse("VALIDATION_ERROR", "Aktierna har redan det aktieslaget. Välj ett annat aktieslag att omvandla till.")
  return {"share_class": share_class, "creates_default": creates_default, "class_id": class_id, "to_class_id": to_class_id}


def _party_ref(input_: Mapping[str, Any], role: Literal["to", "counterparty"]) -> PartyRef | None:
  if party_id := input_.get(f"{role}_party_id"):
    return {"party_id": party_id}
  name, org_number = input_.get(f"{role}_name"), input_.get(f"{role}_org_number")
  if not name or not js_trim(name):
    return None
  kind: PartyKind = input_.get(f"{role}_kind") or ("company" if org_number else "person")
  return {"name": name, "kind": kind, "org_number": org_number}


def entry_parties(input_: Mapping[str, Any]) -> tuple[PartyRef | None, PartyRef | None]:
  """(who gets the shares, who holds the pant or nyttjanderätt), as the caller names them."""
  kind = input_["kind"]
  to = _party_ref(input_, "to") if kind in RECEIVER_KINDS else None
  counterparty = _party_ref(input_, "counterparty") if kind in COUNTERPARTY_KINDS else None
  if kind in RECEIVER_KINDS and to is None:
    refuse("BOLAGET_PARTY_INVALID", "Ange vem som får aktierna.")
  if kind in COUNTERPARTY_KINDS and counterparty is None:
    refuse("BOLAGET_PARTY_INVALID", "Ange panthavaren." if kind == "pant" else "Ange den som har nyttjanderätten.")
  if kind in HOLDER_KINDS and not input_.get("from_party_id"):
    refuse("BOLAGET_PARTY_INVALID", "Ange nuvarande ägare av aktierna.")
  return to, counterparty


def entry_range(input_: Mapping[str, Any], events: Sequence[ShareEvent], event_date: str, class_id: str | None) -> tuple[int | None, int | None]:
  """The share numbers: given, or for a count the next free numbers (an issue) or the holder's lowest block that fits."""
  kind = input_["kind"]
  if kind not in _RANGE_KINDS:
    return None, None
  start: int | None = input_.get("range_start")
  end: int | None = input_.get("range_end")
  count: int | None = input_.get("share_count") or None
  if start is None and count and kind in ISSUE_KINDS:
    start = next_free_share_number(stored_register(events)["ranges"])
  elif start is None and count and kind in HOLDER_KINDS:
    held = [r for r in stored_register(events, event_date)["ranges"] if (r["party_id"], r["share_class_id"]) == (input_["from_party_id"], class_id)]
    start = next((r["range_start"] for r in held if r["range_end"] - r["range_start"] + 1 >= count), None)
  if start is None:
    refuse("SHARE_REGISTER_RANGE_REQUIRED")
  # A first number with a count names the block: 500 shares from number 1 are 1 to 500, not share 1 alone.
  if end is None:
    end = start + count - 1 if count else start
  if end < start:
    refuse("SHARE_REGISTER_RANGE_REQUIRED")
  if count and end - start + 1 != count:
    refuse("VALIDATION_ERROR", f"Antalet aktier ({count}) stämmer inte med aktienumren {start}-{end}. Ange det ena eller rätta det andra.")
  return start, end


def is_completion_only(input_: Mapping[str, Any]) -> bool:
  """A note that only completes the setup brings no text of its own: the register's note of the completion is the entry, and no other is
  made."""
  return input_["kind"] == "anteckning" and bool(input_.get("completes_setup")) and not js_trim(input_.get("note") or "")


def check_what_the_kind_needs(input_: Mapping[str, Any]) -> None:
  kind = input_["kind"]
  problem: str | None = None
  if kind in RENUMBER_KINDS and (input_.get("ratio") or 0) < 2:
    problem = "Ange kvoten (minst 2)."
  elif kind == "overlatelse" and not input_.get("transfer_reason"):
    problem = "Ange grunden för överlåtelsen (köp, gåva, arv ...)."
  elif kind == "aktiebrev" and not (js_trim(input_.get("aktiebrev_number") or "") and input_.get("aktiebrev_action")):
    problem = "Ange aktiebrevets nummer och om det utfärdas eller makuleras."
  elif kind in COUNTERPARTY_KINDS and not input_.get("note_status"):
    problem = "Ange om anteckningen öppnas eller avslutas."
  elif kind in ("anteckning", "rattelse") and not js_trim(input_.get("note") or "") and not is_completion_only(input_):
    problem = "Ange varför anteckningen rättas." if kind == "rattelse" else "Skriv anteckningen."
  if problem:
    refuse("VALIDATION_ERROR", problem)


def candidate_entry(
  input_: Mapping[str, Any],
  *,
  days: tuple[str, str | None],
  entry_class: EntryClass,
  parties: tuple[PartyRef | None, PartyRef | None],
  numbers: tuple[int | None, int | None],
) -> ShareEvent:
  """The entry as the register would hold it, with only the fields its kind has."""
  kind = input_["kind"]
  to, counterparty = parties

  def only(kinds: Sequence[str], field: str) -> Any:
    return input_.get(field) if kind in kinds else None

  return {
    "id": _CANDIDATE,
    "event_number": 0,
    "event_date": days[0],
    "occurred_on": days[1],
    "kind": kind,
    "share_class_id": entry_class["class_id"],
    "to_share_class_id": entry_class["to_class_id"],
    "from_party_id": only(HOLDER_KINDS, "from_party_id"),
    "to_party_id": (to.get("party_id") or NEW_TO) if to else None,
    "range_start": numbers[0],
    "range_end": numbers[1],
    "transfer_reason": only(("overlatelse",), "transfer_reason"),
    "price_total": input_.get("price_total"),
    "ratio": only(RENUMBER_KINDS, "ratio"),
    "aktiebrev_number": js_trim(input_["aktiebrev_number"]) if kind == "aktiebrev" else None,
    "aktiebrev_action": only(("aktiebrev",), "aktiebrev_action"),
    "counterparty_party_id": (counterparty.get("party_id") or NEW_COUNTERPARTY) if counterparty else None,
    "note_status": only(COUNTERPARTY_KINDS, "note_status"),
    "corrects_event_id": only(("rattelse",), "corrects_event_id"),
    "registered_on": input_.get("registered_on"),
    "decision_id": input_.get("decision_id"),
    "document_id": input_.get("document_id"),
    "journal_entry_id": None,
    "note": js_trim(input_.get("note") or "") or None,
    "created_at": days[0],
  }


def replay_with(events: Sequence[ShareEvent], candidate: ShareEvent) -> tuple[ReplayResult, ReplayResult]:
  """The register on the entry's day (before it, with it). The whole history must still hold with the entry in it (the database checks
  the holdings again). A note entry already stored that the history cannot hold is not this entry's doing, and must not stop the rättelse
  that voids it; one this entry brings about is refused."""
  if candidate["kind"] == "rattelse":
    if not candidate["corrects_event_id"]:
      refuse("SHARE_REGISTER_CORRECTION_INVALID")
    check_correction(events, candidate["corrects_event_id"])
  with_entry = [*events, candidate]
  already_broken = {problem["event_id"] for problem in stored_register(events)["note_problems"]}
  for problem in stored_register(with_entry)["note_problems"]:
    if problem["event_id"] not in already_broken:
      raise ShareRegisterError("SHARE_REGISTER_NOTE_INVALID", problem["message"], problem["event_number"] or None)
  return stored_register(events, candidate["event_date"]), stored_register(with_entry, candidate["event_date"])


def entry_warnings(
  input_: Mapping[str, Any], share_class: ShareClass | None, to: PartyRef | None, matched: Sequence[MatchedParty], *, completes_setup: bool
) -> Warnings:
  """What a person must judge."""
  kind = input_["kind"]
  out: Warnings = []
  if completes_setup:
    out.append(
      warning(
        "SHARE_REGISTER_SETUP_COMPLETES",
        "Med den här anteckningen är aktieboken upplagd och tas i bruk. Härefter dateras varje anteckning den dag den förs in, och ingående "
        + "innehav kan inte längre föras in. Det kan inte ångras. En aktiebok som fördes tidigare ska bevaras i minst tio år (5 kap. 3 § ABL).",
        "With this entry the share register is set up and taken into use. From then on every entry carries the day it is made, and no opening "
        + "holding is taken. This cannot be undone. A share register kept before must be kept for at least ten years (ABL 5:3).",
      )
    )
  restricted = share_class and (share_class["forbehall_samtycke"] or share_class["forbehall_forkop"] or share_class["forbehall_hembud"])
  if kind == "overlatelse" and restricted and not input_.get("forbehall_cleared"):
    out.append(
      warning(
        "SHARE_REGISTER_FORBEHALL_OPEN",
        "Aktieslaget har samtyckes-, förköps- eller hembudsförbehåll. Kontrollera att förbehållet är hanterat innan överlåtelsen förs in.",
        "The share class carries a consent, pre-emption or right-of-first-refusal clause. Check it has been handled before entering the transfer.",
      )
    )
  if kind == "ingaende":
    out.append(
      warning(
        "SHARE_REGISTER_KEEP_EARLIER_REGISTER",
        "Ett ingående innehav förs in från den aktiebok bolaget har fört tidigare, med de aktienummer som står där. Den tidigare aktieboken ska "
        + "bevaras i minst tio år efter att alla aktier har förts in här (5 kap. 3 § ABL).",
        "An opening holding is carried over from the share register the company kept before, with the share numbers that register gives. That "
        + "earlier register must be kept for at least ten years after every share has been entered here (ABL 5:3).",
      )
    )
  if kind == "nyemission" and not input_.get("registered_on"):
    out.append(
      warning(
        "SHARE_REGISTER_NOT_REGISTERED",
        "De tilldelade aktierna förs in nu (13 kap. 18 § ABL). En införd anteckning ändras inte: när Bolagsverket har registrerat emissionen förs "
        + "registreringsdagen in som en egen anteckning.",
        "The allotted shares are entered now (ABL 13:18). An entry is never changed: once Bolagsverket has registered the issue, record the "
        + "registration date as a note of its own.",
      )
    )
  if kind == "fondemission" and not input_.get("registered_on"):
    out.append(
      warning(
        "SHARE_REGISTER_FONDEMISSION_NOT_REGISTERED",
        "Aktier från en fondemission förs in i aktieboken först när Bolagsverket har registrerat beslutet (12 kap. 10 § ABL). Ange "
        + "registreringsdagen, eller vänta med anteckningen tills beslutet är registrerat.",
        "Bonus shares are entered in the share register only once Bolagsverket has registered the decision (ABL 12:10). Give the registration "
        + "date, or wait with the entry until the decision is registered.",
      )
    )
  for match in matched:
    out.append(
      warning(
        "BOLAGET_PARTY_MATCHED_EXISTING",
        f"{match['name']} finns redan i bolagets register och anteckningen förs på den personen. Gäller det någon annan med samma namn, lägg in "
        + "personen som ny.",
        f"{match['name']} is already in the company's registers and the entry is made for that person. If this is somebody else with the same "
        + "name, enter them as a new person.",
      )
    )
  if to and not to.get("party_id") and (to.get("kind") or "person") == "person":
    out.append(
      warning(
        "BOLAGET_PERSONNUMMER_MISSING",
        "Lägg till personnummer och adress för den nya ägaren under Aktiebok (5 kap. 5 § ABL).",
        "Add the new holder's personnummer and address in Aktiebok (ABL 5:5).",
      )
    )
  return out


def _shares_of(ranges: Sequence[HoldingRange], party_id: str) -> int:
  return sum(r["range_end"] - r["range_start"] + 1 for r in ranges if r["party_id"] == party_id)


def entry_preview(
  input_: Mapping[str, Any],
  candidate: ShareEvent,
  events: Sequence[ShareEvent],
  replays: tuple[ReplayResult, ReplayResult],
  *,
  entry_class: EntryClass,
  parties: tuple[PartyRef | None, PartyRef | None],
  matched: Sequence[MatchedParty],
  in_use: bool,
  warnings: Warnings,
) -> dict[str, Any]:
  """The entry as it would be made, with the holdings before and after of the holders it changes: the parties it names; for a rättelse the
  parties of the entry it voids; for a split or a sammanläggning every holder, since every share is renumbered."""
  before, after = replays
  to, counterparty = parties
  kind, start, end = candidate["kind"], candidate["range_start"], candidate["range_end"]
  voided = next((e for e in events if e["id"] == candidate["corrects_event_id"]), None)
  touched = [candidate["from_party_id"], candidate["to_party_id"]]
  if voided:
    touched += [voided["from_party_id"], voided["to_party_id"]]
  if kind in RENUMBER_KINDS:
    touched += [r["party_id"] for r in (*before["ranges"], *after["ranges"])]
  share_class, default_code = entry_class["share_class"], "A" if entry_class["creates_default"] else None

  def named(ref: PartyRef | None, *fields: str) -> dict[str, Any] | None:
    if ref is None:
      return None
    return {"party_id": party_id} if (party_id := ref.get("party_id")) else {field: ref.get(field) for field in fields}

  return {
    "kind": kind,
    "kind_label": SHARE_EVENT_LABELS_SV[kind],
    # The day the entry will carry, and the day of the event when that is earlier.
    "event_date": candidate["event_date"],
    "occurred_on": candidate["occurred_on"],
    "register_in_use": in_use,
    "completes_setup": bool(input_.get("completes_setup")),
    "share_class": share_class["code"] if share_class else default_code,
    "creates_share_class": default_code,
    "range_start": start,
    "range_end": end,
    "share_count": end - start + 1 if start is not None and end is not None else None,
    "from_party_id": candidate["from_party_id"],
    "to": named(to, "name", "kind"),
    "counterparty": named(counterparty, "name"),
    "transfer_reason": candidate["transfer_reason"],
    "price_total": candidate["price_total"],
    "ratio": candidate["ratio"],
    "corrects_event_id": candidate["corrects_event_id"],
    "corrects_event_number": voided["event_number"] if voided else None,
    # Send back as expected_last_event_number with the entry itself.
    "last_event_number": last_event_number(events),
    # Named people who were already in the registers: the entry is made for them.
    "matched_parties": list(matched),
    "total_shares_before": before["total_shares"],
    "total_shares_after": after["total_shares"],
    "holders_changed": [
      {
        "party_id": None if party_id.startswith("new:") else party_id,
        "new_party": party_id.startswith("new:"),
        "shares_before": _shares_of(before["ranges"], party_id),
        "shares_after": _shares_of(after["ranges"], party_id),
      }
      for party_id in dict.fromkeys(touched)
      if party_id
    ],
    "warnings": [w["message_sv"] for w in warnings],
    # The code of each warning, in the same order: a caller that says one of them its own way leaves that sentence out by code.
    "warning_codes": [w["code"] for w in warnings],
  }
