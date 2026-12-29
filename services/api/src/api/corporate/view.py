"""The registers as every door answers them (port of src/lib/bolaget/view.ts; dashboard, v1, MCP): names and masked identities only,
never a personnummer."""

from collections.abc import Mapping
from typing import Any

from api.corporate.pdf_data import describe_event
from api.corporate.register_state import next_free_share_number, voided_event_ids
from api.corporate.types import HOLDINGS_FLAG_ROLES, SHARE_EVENT_LABELS_SV, RegisterParty


def _identity(party: RegisterParty | None) -> str | None:
  """The masked personnummer (XXXXXXXX-1234), org number or masked foreign identity number; None when missing."""
  if party is None:
    return None
  if party["kind"] == "company":
    return party["org_number"] if party["org_number"] is not None else party["foreign_id_masked"]
  for number in (party["personnummer_masked"], party["foreign_id_masked"]):
    if number is not None:
      return number
  return f"född {party['birth_date']}" if party["birth_date"] else None


_CLASS_TERMS = (
  "code",
  "name",
  "votes_per_share",
  "forbehall_samtycke",
  "forbehall_forkop",
  "forbehall_hembud",
  "forbehall_omvandling",
  "forbehall_inlosen",
  "forbehall_text",
  "bolagsordning_reference",
)


def share_register_view(data: Mapping[str, Any], roles: Mapping[str, Any] | None) -> dict[str, Any]:
  """The register (a ShareRegisterData) on its day: the classes, the holders, the notes and the share capital check.

  `setup_completed_at` is when the register was taken into use, None while it is set up: in use, an entry carries the day it is made and
  no ingaende entry is taken. `incomplete` counts the holders a person must still complete for the printout (ABL 5:5). `note_problems`
  are the stored note entries the history cannot hold, left out of `notes`; each is voided with a rättelse. `last_event_number` (0
  without entries) is sent as expected_last_event_number with a new entry."""
  parties, summary = data["parties"], data["summary"]
  # Board member, suppleant or VD on the day (ABL 8:45).
  officers = {r["party_id"] for r in (roles["roles"] if roles else []) if r["active"] and r["role"] in HOLDINGS_FLAG_ROLES}
  totals = {c["share_class_id"]: c for c in summary["classes"]}
  none_held = {"shares": 0, "votes": 0}

  def holder(h: Mapping[str, Any]) -> dict[str, Any]:
    party = parties.get(h["party_id"])
    return {
      "party_id": h["party_id"],
      "name": party["name"] if party else "okänd",
      "kind": party["kind"] if party else "person",
      "identity": _identity(party),
      "has_address": bool(party and party["address"]),
      "shares": h["shares"],
      "votes": h["votes"],
      "capital_pct": h["capital_pct"],
      "votes_pct": h["votes_pct"],
      "by_class": h["by_class"],
      "ranges": [{key: r[key] for key in ("range_start", "range_end", "share_class_id")} for r in h["ranges"]],
      "officer": h["party_id"] in officers,
    }

  def note(n: Mapping[str, Any]) -> dict[str, Any]:
    counterparty = parties.get(n["counterparty_party_id"]) if n["counterparty_party_id"] else None
    return {
      "kind": n["kind"],
      "range_start": n["range_start"],
      "range_end": n["range_end"],
      "aktiebrev_number": n["aktiebrev_number"],
      "counterparty_party_id": n["counterparty_party_id"],
      "counterparty_name": counterparty["name"] if counterparty else None,
      "event_number": n["event_number"],
      "event_date": n["event_date"],
    }

  holders = [holder(h) for h in summary["holders"]]
  return {
    "as_of": data["as_of"],
    "is_avstamningsbolag": data["is_avstamningsbolag"],
    "setup_completed_at": data["setup_completed_at"],
    "total_shares": summary["total_shares"],
    "total_votes": summary["total_votes"],
    "next_free_share_number": next_free_share_number(data["replay"]["ranges"]),
    "classes": [
      {"share_class_id": c["id"], **{key: c[key] for key in _CLASS_TERMS}, **{key: totals.get(c["id"], none_held)[key] for key in none_held}}
      for c in data["classes"]
    ],
    "holders": holders,
    "notes": [note(n) for n in data["replay"]["annotations"]],
    "reconciliation": data["reconciliation"],
    "incomplete": {
      "without_identity": sum(not h["identity"] for h in holders),
      "without_address": sum(not h["has_address"] for h in holders),
    },
    "note_problems": [
      {"share_register_event_id": p["event_id"], **{key: p[key] for key in ("event_number", "event_date", "kind", "message")}} for p in data["note_problems"]
    ],
    "events_count": len(data["events"]),
    "last_event_number": max((e["event_number"] for e in data["events"]), default=0),
  }


_EVENT_COLUMNS = (
  "corrects_event_id",
  "share_class_id",
  "from_party_id",
  "to_party_id",
  "counterparty_party_id",
  "range_start",
  "range_end",
  "transfer_reason",
  "price_total",
  "ratio",
  "aktiebrev_number",
  "aktiebrev_action",
  "note_status",
  "registered_on",
  "decision_id",
  "document_id",
  "journal_entry_id",
  "note",
)


def share_events_view(data: Mapping[str, Any]) -> list[dict[str, Any]]:
  """Every entry with its Swedish sentence and whether a rättelse voided it, in entry order. `data`: {events, parties, classes}."""
  events = data["events"]
  voided, by_id = voided_event_ids(events), {e["id"]: e for e in events}
  return [
    {
      "share_register_event_id": e["id"],
      "event_number": e["event_number"],
      "event_date": e["event_date"],
      "occurred_on": e.get("occurred_on"),
      "entered_at": e["created_at"],
      "kind": e["kind"],
      "kind_label": SHARE_EVENT_LABELS_SV[e["kind"]],
      "text": describe_event(e, data["parties"], data["classes"], by_id),
      "voided": e["id"] in voided,
      **{column: e[column] for column in _EVENT_COLUMNS},
    }
    for e in events
  ]


def roles_view(roles: Mapping[str, Any]) -> dict[str, Any]:
  """The roles (a RolesView) as the doors answer them: names and masked identity, never a personnummer."""
  return {
    "as_of": roles["as_of"],
    "signatory_rule": roles["signatory_rule"],
    "roles": [
      {
        "company_role_id": r["id"],
        "party_id": r["party_id"],
        "name": r["party"]["name"] if r["party"] else "okänd",
        "kind": r["party"]["kind"] if r["party"] else "person",
        "identity": _identity(r["party"]),
        "role": r["role"],
        "role_label": r["label_sv"],
        **{key: r[key] for key in ("valid_from", "valid_to", "active", "source", "registered_at", "decision_id", "details")},
      }
      for r in roles["roles"]
    ],
    "signatory_rules": [
      {"signatory_rule_id": r["id"], **{key: r[key] for key in ("rule_text", "valid_from", "valid_to", "active", "source", "registered_at")}}
      for r in roles["signatory_rules"]
    ],
  }
