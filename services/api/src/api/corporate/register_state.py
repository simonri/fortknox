"""The aktiebok replayed (port of src/lib/bolaget/register-state.ts): who holds which share numbers on a date, the notes on those shares
(aktiebrev, pant, nyttjanderätt), and what each holder owns of the capital and the votes.

Pure: no I/O. The database holds the same rules for the holdings (share_register_replay) and is the authority: it refuses an entry the
history cannot hold at commit. This copy answers the preview of an entry before it is saved, with a readable reason, and the notes, which
only the app tracks.

Order: by event date, then by entry number (an entry not yet saved goes last on its date, as the database numbers it). A voided entry (one
a rättelse points at) is left out entirely."""

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Final, Literal, TypedDict

from api.common.js_collation import root_collation_key
from api.corporate.types import HOLDER_KINDS, ISSUE_KINDS, HoldingRange, ShareClass
from api.money import Number, round_ore, to_double

type ShareRegisterErrorCode = Literal[
  "SHARE_REGISTER_RANGE_TAKEN",
  "SHARE_REGISTER_NOT_HELD",
  "SHARE_REGISTER_RATIO_MISALIGNED",
  "SHARE_REGISTER_NOTE_INVALID",
  "SHARE_REGISTER_CORRECTION_INVALID",
]


class ShareRegisterError(Exception):
  """Why an entry cannot be held, with the code the database raises for the same reason."""

  def __init__(self, code: ShareRegisterErrorCode, message: str, event_number: int | None = None) -> None:
    self.code = code
    self.event_number = event_number
    super().__init__(message)


def voided_event_ids(events: Iterable[Mapping[str, Any]]) -> set[str]:
  """voidedEventIds: the entries a rättelse took back."""
  return {e["corrects_event_id"] for e in events if e["kind"] == "rattelse" and e["corrects_event_id"]}


def event_order(event: Mapping[str, Any]) -> tuple[str, bool, int]:
  """compareEvents as a sort key: date, then number; an unsaved entry (number 0 or less) last on its date."""
  number = event["event_number"]
  return (event["event_date"], number <= 0, max(number, 0))


type AnnotationKind = Literal["aktiebrev", "pant", "nyttjanderatt"]
_ANNOTATION_KINDS: Final[tuple[AnnotationKind, ...]] = ("aktiebrev", "pant", "nyttjanderatt")


class ShareAnnotation(TypedDict):
  """An open note on a range of share numbers."""

  kind: AnnotationKind
  event_id: str
  event_number: int
  event_date: str
  range_start: int
  range_end: int
  aktiebrev_number: str | None
  counterparty_party_id: str | None
  note: str | None


class NoteProblem(TypedDict):
  """A stored note entry the history cannot hold: left out of the answer and named here, so a read still answers."""

  event_id: str
  event_number: int
  event_date: str
  kind: AnnotationKind
  message: str


class ReplayResult(TypedDict):
  # Holdings with adjacent ranges of the same holder and class joined, by share number.
  ranges: list[HoldingRange]
  annotations: list[ShareAnnotation]
  total_shares: int
  # Empty unless the replay ran with notes="collect" and a stored note entry was left out.
  note_problems: list[NoteProblem]


def _overlaps(a: HoldingRange | ShareAnnotation, start: int, end: int) -> bool:
  return a["range_start"] <= end and start <= a["range_end"]


def _range_text(start: int, end: int) -> str:
  return f"aktie {start}" if start == end else f"aktierna {start}-{end}"


def _without(notes: Iterable[ShareAnnotation], start: int, end: int) -> list[ShareAnnotation]:
  """The notes with the shares [start, end] cut out: zero, one or two pieces of each."""
  out: list[ShareAnnotation] = []
  for note in notes:
    if not _overlaps(note, start, end):
      out.append(note)
      continue
    if note["range_start"] < start:
      out.append({**note, "range_end": start - 1})
    if note["range_end"] > end:
      out.append({**note, "range_start": end + 1})
  return out


def merge_ranges(ranges: Iterable[HoldingRange]) -> list[HoldingRange]:
  """Join adjacent ranges of the same holder and class; sort by share number."""
  out: list[HoldingRange] = []
  for r in sorted(ranges, key=lambda r: r["range_start"]):
    last = out[-1] if out else None
    if last and (last["range_end"] + 1, last["party_id"], last["share_class_id"]) == (r["range_start"], r["party_id"], r["share_class_id"]):
      last["range_end"] = r["range_end"]
    else:
      out.append(r.copy())
  return out


def _moved(state: Iterable[HoldingRange], ev: Mapping[str, Any]) -> list[HoldingRange]:
  """The holdings after shares are transferred, converted or cancelled: the entry's holder must hold them all."""
  start, end, number = ev["range_start"], ev["range_end"], _number(ev)
  out: list[HoldingRange] = []
  covered = 0
  for r in state:
    if not _overlaps(r, start, end):
      out.append(r)
      continue
    if r["party_id"] != ev["from_party_id"] or r["share_class_id"] != ev["share_class_id"]:
      message = f"{_range_text(start, end)} av det aktieslaget ägs inte av överlåtaren den {ev['event_date']}."
      raise ShareRegisterError("SHARE_REGISTER_NOT_HELD", message, number)
    low, high = max(r["range_start"], start), min(r["range_end"], end)
    covered += high - low + 1
    if r["range_start"] < low:
      out.append({**r, "range_end": low - 1})
    if ev["kind"] == "overlatelse":
      out.append({**r, "party_id": ev["to_party_id"], "range_start": low, "range_end": high})
    if ev["kind"] == "omvandling":
      out.append({**r, "share_class_id": ev["to_share_class_id"], "range_start": low, "range_end": high})
    if r["range_end"] > high:
      out.append({**r, "range_start": high + 1})
  if covered != end - start + 1:
    message = f"{_range_text(start, end)} ägs inte alla av överlåtaren den {ev['event_date']}."
    raise ShareRegisterError("SHARE_REGISTER_NOT_HELD", message, number)
  return out


def _number(ev: Mapping[str, Any]) -> int | None:
  number: int = ev["event_number"]
  return number if number > 0 else None


def _joined(state: Iterable[HoldingRange], ev: Mapping[str, Any]) -> list[HoldingRange]:
  """The holdings after a sammanläggning: every holding must divide evenly."""
  ratio: int = ev["ratio"]
  merged = merge_ranges(state)
  for r in merged:
    if (r["range_start"] - 1) % ratio or r["range_end"] % ratio:
      holding = _range_text(r["range_start"], r["range_end"])
      message = f"{holding} går inte att lägga samman {ratio} till 1: varje innehav måste vara jämnt delbart."
      raise ShareRegisterError("SHARE_REGISTER_RATIO_MISALIGNED", message, _number(ev))
  return [{**r, "range_start": (r["range_start"] - 1) // ratio + 1, "range_end": r["range_end"] // ratio} for r in merged]


def _closes(ev: Mapping[str, Any], note: ShareAnnotation) -> bool:
  """An aktiebrev is closed by its number, a pant or nyttjanderätt by its counterparty on these shares."""
  if note["kind"] != ev["kind"]:
    return False
  if ev["kind"] == "aktiebrev":
    return bool(note["aktiebrev_number"] == ev["aktiebrev_number"])
  return note["counterparty_party_id"] == ev["counterparty_party_id"] and _overlaps(note, ev["range_start"] or 0, ev["range_end"] or 0)


def _refused_opening(ev: Mapping[str, Any], start: int, end: int, state: Sequence[HoldingRange], notes: Sequence[ShareAnnotation]) -> str | None:
  """Why the history cannot hold a new note, or None."""
  held = [r for r in state if _overlaps(r, start, end)]
  if sum(min(r["range_end"], end) - max(r["range_start"], start) + 1 for r in held) != end - start + 1:
    return f"{_range_text(start, end)} finns inte i aktieboken den {ev['event_date']}."
  if ev["kind"] != "aktiebrev":
    return None
  # An aktiebrev is made out to one holder (ABL 6:2).
  if len({r["party_id"] for r in held}) > 1:
    return f"{_range_text(start, end)} ägs av flera; ett aktiebrev utfärdas till en ägare."
  for note in notes:
    if note["kind"] == "aktiebrev" and (note["aktiebrev_number"] == ev["aktiebrev_number"] or _overlaps(note, start, end)):
      return f"Aktiebrev {note['aktiebrev_number']} gäller redan {_range_text(note['range_start'], note['range_end'])}. Makulera det först."
  return None


def _annotated(
  ev: Mapping[str, Any], kind: AnnotationKind, state: Sequence[HoldingRange], notes: Sequence[ShareAnnotation]
) -> tuple[list[ShareAnnotation], str | None]:
  """The notes after an aktiebrev, pant or nyttjanderätt entry, or why the history cannot hold it."""
  start, end = ev["range_start"] or 0, ev["range_end"] or 0
  opening = ev["aktiebrev_action"] == "issued" if kind == "aktiebrev" else ev["note_status"] == "open"
  if opening:
    if refused := _refused_opening(ev, start, end, state, notes):
      return [*notes], refused
    opened: ShareAnnotation = {
      "kind": kind,
      "event_id": ev["id"],
      "event_number": ev["event_number"],
      "event_date": ev["event_date"],
      "range_start": start,
      "range_end": end,
      "aktiebrev_number": ev["aktiebrev_number"],
      "counterparty_party_id": ev["counterparty_party_id"],
      "note": ev["note"],
    }
    return [*notes, opened], None
  if not any(_closes(ev, note) for note in notes):
    if kind == "aktiebrev":
      return [*notes], f"Det finns inget utfärdat aktiebrev {ev['aktiebrev_number'] or ''} att makulera."
    return [*notes], f"Det finns ingen öppen anteckning att avsluta på {_range_text(start, end)}."
  if kind == "aktiebrev":
    return [note for note in notes if not _closes(ev, note)], None
  return [piece for note in notes for piece in (_without([note], start, end) if _closes(ev, note) else [note])], None


def replay_share_register(events: Sequence[Mapping[str, Any]], as_of: str | None = None, *, notes: Literal["strict", "collect"] = "strict") -> ReplayResult:
  """The register after the entries dated on or before `as_of` (all when None). Raises ShareRegisterError on the first entry the history
  cannot hold.

  `notes` is what an aktiebrev, pant or nyttjanderätt entry the history cannot hold does. "strict" raises, which is the check of an entry
  before it is saved. "collect" leaves the entry out and names it in `note_problems`: the database validates holdings but not notes, so a
  read of the stored register must answer even when two note entries collide, and a rättelse must still be possible. Holdings always
  raise."""
  voided = voided_event_ids(events)
  counted = [e for e in events if e["kind"] != "rattelse" and e["id"] not in voided and (as_of is None or e["event_date"] <= as_of)]
  state: list[HoldingRange] = []
  open_notes: list[ShareAnnotation] = []
  problems: list[NoteProblem] = []
  for ev in sorted(counted, key=event_order):
    kind = ev["kind"]
    if kind in ISSUE_KINDS:
      start, end = ev["range_start"], ev["range_end"]
      if taken := next((r for r in state if _overlaps(r, start, end)), None):
        numbers = _range_text(max(taken["range_start"], start), min(taken["range_end"], end))
        advice = "Nya aktier får nästa lediga nummer. Har en införd anteckning fel nummer rättas den först."
        raise ShareRegisterError("SHARE_REGISTER_RANGE_TAKEN", f"{numbers} finns redan i aktieboken. {advice}", _number(ev))
      state.append({"share_class_id": ev["share_class_id"], "party_id": ev["to_party_id"], "range_start": start, "range_end": end})
    elif kind in HOLDER_KINDS:
      state = _moved(state, ev)
      # Cancelled shares take their notes with them.
      if kind == "indragning":
        open_notes = _without(open_notes, ev["range_start"], ev["range_end"])
    elif kind == "split":
      ratio = ev["ratio"]
      state = [{**r, "range_start": (r["range_start"] - 1) * ratio + 1, "range_end": r["range_end"] * ratio} for r in state]
      open_notes = [{**n, "range_start": (n["range_start"] - 1) * ratio + 1, "range_end": n["range_end"] * ratio} for n in open_notes]
    elif kind == "sammanlaggning":
      state, ratio = _joined(state, ev), ev["ratio"]
      open_notes = [{**n, "range_start": (n["range_start"] - 1) // ratio + 1, "range_end": -(-n["range_end"] // ratio)} for n in open_notes]
    elif kind in _ANNOTATION_KINDS:
      open_notes, refused = _annotated(ev, kind, state, open_notes)
      if refused is not None:
        # Refused before it is saved, left out and named when it is already stored.
        if notes == "strict":
          raise ShareRegisterError("SHARE_REGISTER_NOTE_INVALID", refused, _number(ev))
        problems.append({"event_id": ev["id"], "event_number": ev["event_number"], "event_date": ev["event_date"], "kind": kind, "message": refused})
    # anteckning: a dated note, no effect on holdings.
  ranges = merge_ranges(state)
  return {
    "ranges": ranges,
    "annotations": sorted(open_notes, key=lambda note: note["range_start"]),
    "total_shares": sum(r["range_end"] - r["range_start"] + 1 for r in ranges),
    "note_problems": problems,
  }


def check_correction(events: Sequence[Mapping[str, Any]], corrects_event_id: str) -> None:
  """Check a rättelse before it is saved: it voids one earlier entry that is not itself a rättelse, once."""
  target = next((e for e in events if e["id"] == corrects_event_id), None)
  if target is None or target["kind"] == "rattelse":
    message = "Rättelsen måste gälla en tidigare anteckning i aktieboken som inte själv är en rättelse."
    raise ShareRegisterError("SHARE_REGISTER_CORRECTION_INVALID", message)
  if corrects_event_id in voided_event_ids(events):
    raise ShareRegisterError("SHARE_REGISTER_CORRECTION_INVALID", "Anteckningen är redan rättad.")


class ClassTotal(TypedDict):
  share_class_id: str
  code: str
  shares: int
  votes: Decimal


class ClassShares(TypedDict):
  share_class_id: str
  code: str
  shares: int


class HolderSummary(TypedDict):
  party_id: str
  shares: int
  votes: Decimal
  # Share of the capital (all shares) and of the votes, percent with two decimals.
  capital_pct: Decimal
  votes_pct: Decimal
  by_class: list[ClassShares]
  ranges: list[HoldingRange]


class HoldingsSummary(TypedDict):
  total_shares: int
  total_votes: Decimal
  classes: list[ClassTotal]
  holders: list[HolderSummary]


def _pct(part: Number, whole: Number) -> Decimal:
  return round_ore(to_double(part) / to_double(whole) * 100) if whole > 0 else Decimal(0)


def summarize_holdings(ranges: Sequence[HoldingRange], classes: Sequence[ShareClass]) -> HoldingsSummary:
  """Capital and votes per holder, the most votes first; votes per share from the classes."""
  class_by_id = {c["id"]: c for c in classes}
  held: dict[str, list[HoldingRange]] = {}

  def shares_by_class(own: Iterable[HoldingRange]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for r in own:
      counts[r["share_class_id"]] = counts.get(r["share_class_id"], 0) + r["range_end"] - r["range_start"] + 1
    return counts

  def votes(counts: Mapping[str, int]) -> Decimal:
    return sum((n * Decimal(class_by_id[c]["votes_per_share"] if c in class_by_id else 1) for c, n in counts.items()), Decimal(0))

  def code(share_class_id: str) -> str:
    return class_by_id[share_class_id]["code"] if share_class_id in class_by_id else "?"

  for r in ranges:
    held.setdefault(r["party_id"], []).append(r)
  shares_of_class = shares_by_class(ranges)
  total_shares, total_votes = sum(shares_of_class.values()), votes(shares_of_class)
  holders: list[HolderSummary] = []
  for party_id, own in held.items():
    counts = shares_by_class(own)
    shares, own_votes = sum(counts.values()), votes(counts)
    holders.append(
      {
        "party_id": party_id,
        "shares": shares,
        "votes": own_votes,
        "capital_pct": _pct(shares, total_shares),
        "votes_pct": _pct(own_votes, total_votes),
        "by_class": [{"share_class_id": c, "code": code(c), "shares": n} for c, n in counts.items()],
        "ranges": sorted(own, key=lambda r: r["range_start"]),
      }
    )
  holders.sort(key=lambda h: (-h["votes"], -h["shares"], root_collation_key(h["party_id"])))
  return {
    "total_shares": total_shares,
    "total_votes": total_votes,
    "classes": [{"share_class_id": c, "code": code(c), "shares": n, "votes": votes({c: n})} for c, n in shares_of_class.items()],
    "holders": holders,
  }


def next_free_share_number(ranges: Iterable[HoldingRange]) -> int:
  """One after the highest number held now."""
  return max((r["range_end"] for r in ranges), default=0) + 1
