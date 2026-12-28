"""The behandlingshistorik's events beside the ledger and the imports: collection cases, program versions, Arkiv's facts and schema
versions, and the decisions on bank lines, underlag and staged operations (from src/lib/reports/behandlingshistorik.ts)."""

import math
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from typing import Any

from api.agent.grants.types import parse_grant_policy_version
from api.agent.suggestion_log.approval_door import ApprovalDoor, approval_door_of
from api.agent.suggestion_log.receipts import DecisionReceipt, SubjectKind
from api.common.dates import today_iso_stockholm
from api.common.js_collation import root_collation_key
from api.companies.attribution import agent_display_name
from api.reports import behandlingshistorik_labels as labels
from api.reports.behandlingshistorik_types import BehandlingshistorikCategory, BehandlingshistorikSource
from api.reports.behandlingshistorik_values import (
  RawActor,
  RawEvent,
  Row,
  UserLabels,
  format_actor_label,
  instant,
  length,
  normalise_actor_type,
  system_actor,
  text_of,
  to_iso,
  user_actor,
)


def _event(
  source: BehandlingshistorikSource,
  category: BehandlingshistorikCategory,
  id_: str,
  occurred_at: str,
  code: str,
  event: str,
  object_: str | None,
  actor: RawActor,
  details: list[str],
  *,
  count: int = 1,
) -> RawEvent:
  return {
    "id": id_,
    "occurred_at": occurred_at,
    "category": category,
    "code": code,
    "event": event,
    "object": object_,
    "actor": actor,
    "details": details,
    "source": source,
    "count": count,
  }


# ── collection cases ────────────────────────────────────────────────────
#
# Handing an invoice over changes how its kundfordran is processed: Fortknox's own reminders stop and the provider pursues the
# customer until the case closes. Neither that nor a decision on the case is a bokföringspost, so they are under Övrigt.


def _case_object(row: Row | None) -> str:
  number = row["invoice_number"] if row else None
  return f"Faktura {number}" if number else "Faktura"


def collection_case_events(row: Row) -> list[RawEvent]:
  """collectionCaseEvents: the handover and, once the provider closed it, the close of one case. A handover that never reached the
  provider changed nothing."""
  if row["submission_status"] not in ("submitted", "registered"):
    return []
  object_ = _case_object(row)
  details = [f"Ärendenummer: {row['provider_case_number']}"] if row["provider_case_number"] else []
  details.append("Fortknox skickar inga egna påminnelser för fakturan medan ärendet är öppet")
  code, event = "collection_case.handed_over", "Faktura lämnad till inkasso"
  events = [
    _event(
      "collection_case",
      "ovrigt",
      f"collection:{row['id']}:opened",
      instant(row, "opened_at"),
      code,
      event,
      object_,
      user_actor(row["opened_by"]),
      details,
    )
  ]
  if row["closed_at"]:
    reason = row["close_reason"]
    details = [f"Orsak: {labels.COLLECTION_CLOSE_REASON_LABELS.get(reason, reason)}"] if reason else []
    code, event, actor = "collection_case.closed", "Inkassoärende avslutat", system_actor("inkassobolaget")
    events.append(_event("collection_case", "ovrigt", f"collection:{row['id']}:closed", instant(row, "closed_at"), code, event, object_, actor, details))
  return events


def collection_decision_event(row: Row, case: Row | None) -> RawEvent:
  """collectionDecisionEvent: a decision the company took on a case: who decided, and through which door."""
  raw: Mapping[str, Any] = row["raw"] or {}
  action = text_of(raw.get("action")) or row["label"]
  details: list[str] = []
  if until := text_of(raw.get("until")):
    details.append(f"Till och med {until}")
  if text_of(raw.get("bank_checked_at")):
    attested = "Banken kontrollerad; användaren intygade att fakturan inte är betald"
    details.append(attested if raw.get("bank_attested") is True else "Banken kontrollerad: ingen obokförd inbetalning")
  if dismissed := length(raw.get("dismissed_transaction_ids")):
    details.append(f"{dismissed} banktransaktioner bedömda som inte betalning av fakturan")
  if raw.get("withdraw_fee_acknowledged") is True:
    details.append("Användaren godkände att återkallelsen kan kosta en avgift")
  if raw.get("channel") == "agent":
    details.append("Föreslaget av en agent eller API-nyckel")
  event = f"Inkassoärende: {labels.COLLECTION_ACTION_LABELS.get(action, action)}"
  return _event(
    "collection_case",
    "ovrigt",
    f"collection-decision:{row['id']}",
    instant(row, "occurred_at"),
    "collection_case.decision",
    event,
    _case_object(case),
    user_actor(row["actor_user_id"]),
    details,
  )


# ── program versions (p. 9.16 "nya programversioner") ───────────────────


def app_release_event(row: Row) -> RawEvent:
  """appReleaseEvent: a program version first seen in production."""
  detail = "Registrerad av systemet när versionen började svara" if row["source"] == "runtime" else f"Källa: {row['source']}"
  at, version = instant(row, "first_seen_at"), row["version"]
  return _event("audit_log", "ovrigt", f"release:{version}", at, "system.release", "Ny programversion i drift", version, system_actor(), [detail])


def app_release_events(rows: Iterable[Row]) -> list[RawEvent]:
  """appReleaseEvents: program versions rolled up per Swedish calendar day. The statutory unit is the date a change was introduced,
  and one event per build would drown the year; the day names every build, so which versions ran that day can be reconstructed."""
  by_day: dict[str, list[Row]] = {}
  for row in rows:
    at = to_iso(row["first_seen_at"])
    if at:
      by_day.setdefault(today_iso_stockholm(datetime.fromisoformat(at)), []).append(row)
  events: list[RawEvent] = []
  for day, group in by_day.items():
    if len(group) == 1:
      events.append(app_release_event(group[0]))
      continue
    versions, at = [row["version"] for row in group], instant(group[0], "first_seen_at")
    code, event, object_ = "system.release.bulk", "Nya programversioner i drift", f"{len(versions)} versioner"
    listed = [", ".join(versions)]
    events.append(_event("audit_log", "ovrigt", f"release:{day}:bulk", at, code, event, object_, system_actor(), listed, count=len(versions)))
  return events


# ── Arkiv: the facts it holds, and the schema and software versions that read them ─

ARKIV_ACTOR = system_actor("Arkiv")


def company_fact_events(row: Row, label_of: Callable[[str], str]) -> list[RawEvent]:
  """companyFactEvents: a fact recorded or replaced, and its deprecation."""
  object_ = f"{label_of(row['predicate'])}: {row['value_text']}"
  code, event = ("fact.superseded", "Faktum ersatt") if row["supersedes_id"] else ("fact.recorded", "Faktum fastställt")
  details = [labels.FACT_SOURCE_LABELS.get(row["source_kind"], row["source_kind"])]
  if row["rationale"]:
    details.append(row["rationale"])
  approver = row["approved_by_user_id"]
  actor = user_actor(approver) if approver else ARKIV_ACTOR
  events = [_event("audit_log", "arkiv", f"fact:{row['id']}", instant(row, "sys_from"), code, event, object_, actor, details)]
  if row["rank"] == "deprecated" and row["sys_to"]:
    details = [row["deprecation_reason"]] if row["deprecation_reason"] else []
    at = instant(row, "sys_to")
    events.append(_event("audit_log", "arkiv", f"fact:{row['id']}:deprecated", at, "fact.deprecated", "Faktum avfärdat", object_, ARKIV_ACTOR, details))
  return events


def arkiv_activity_events(rows: Iterable[Row]) -> list[RawEvent]:
  """arkivActivityEvents: one event per extraction schema version and per software version, dated the first time this company's
  documents met it."""
  first: dict[tuple[str, str, Any], RawEvent] = {}
  for row in sorted(rows, key=lambda r: root_collation_key(r["started_at"])):
    at = instant(row, "started_at")
    schema, version = row["schema_type"], row["schema_version"]
    if schema and version is not None and ("schema", schema, version) not in first:
      code, event, object_ = "arkiv.schema_in_use", "Extraktionsschema togs i bruk", f"{schema} version {version}"
      details = [f"Modeller: {', '.join(row['model_ids'])}"] if row["model_ids"] else []
      first["schema", schema, version] = _event("audit_log", "arkiv", f"arkiv:{row['id']}:schema", at, code, event, object_, ARKIV_ACTOR, details)
    agent, build = row["agent_name"], row["agent_version"]
    if agent and build and ("agent", agent, build) not in first:
      code, event, object_ = "arkiv.agent_in_use", "Programvaruversion togs i bruk i Arkiv", f"{agent} version {build}"
      first["agent", agent, build] = _event("audit_log", "arkiv", f"arkiv:{row['id']}:agent", at, code, event, object_, ARKIV_ACTOR, [])
  return list(first.values())


# ── Beslut och förslag: decisions read as their receipts ────────────────


def _subject(kind: SubjectKind) -> str:
  return labels.DECISION_SUBJECT_LABELS[kind]["one"]


def _receipt_door(r: DecisionReceipt) -> ApprovalDoor | None:
  """The door a key's approval of a staged operation came through; None for anything else."""
  return approval_door_of(r["policy_version"]) if r["subject_kind"] == "operation" else None


def _decision_event_label(r: DecisionReceipt) -> str:
  if r["outcome"] == "dismissed":
    return "Banktransaktion ignorerad" if r["subject_kind"] == "bank_line" else "Underlag raderat"
  if r["subject_kind"] != "operation":
    return labels.DECISION_OUTCOME_LABELS[r["outcome"]]
  # An approval books exactly what was staged: no suggestion to follow or change.
  if parse_grant_policy_version(r["policy_version"]):
    return "Bokfört automatiskt enligt regel"
  match _receipt_door(r):
    case "mcp_view":
      return "Agentförslag godkänt i granskningsrutan"
    case "mcp_chat":
      return "Agentförslag godkänt av AI-assistenten"
    case _:
      return "Agentförslag godkänt"


def _approval_door_details(r: DecisionReceipt) -> list[str]:
  """Who approved, by the door: the server never sees the chat, so an AI's approval cannot say whether a person asked for it there,
  and a click in the approval view is the client's word for it."""
  by = r["decided_by"]
  client = agent_display_name(by["actor_type"], by["label"]) if by["label"] else "AI-klienten"
  match _receipt_door(r):
    case "mcp_view":
      attested = "(intygat av klienten, inte en inloggning i Fortknox)"
      return [f"Godkännande: en person klickade Godkänn i granskningsrutan i {client} {attested}"]
    case "mcp_chat":
      return [f"Godkännande: AI-assistenten ({client}) godkände förslaget själv; om en person bad om det i chatten syns inte i Fortknox"]
    case _:
      return []


def _provenance_details(r: DecisionReceipt) -> list[str]:
  """Rules, policy and guards the decision was made under, as recorded then."""
  details = [f"Regelversion: {r['rule_version']}"] if r["rule_version"] else []
  if r["policy_version"]:
    band = r["confidence_band"]
    details.append(f"Policy: {r['policy_version']}{f', bedömning: {labels.DECISION_BAND_LABELS[band]}' if band else ''}")
  if r["checks"] is not None:
    details.append(f"Kontroller: {len(r['checks'])}")
    for check in r["checks"]:
      if check["result"] == "pass":
        continue
      result = "med varning" if check["result"] == "warn" else "underkänd"
      reason = f" ({check['detail']})" if check["detail"] else ""
      details.append(f"Kontroll {result}: {labels.DECISION_CHECK_LABELS.get(check['id'], check['id'])}{reason}")
  return details


def _proposer(r: DecisionReceipt, user_labels: UserLabels) -> str | None:
  """The agent and the person it staged the proposal for; None for a person's own."""
  by = r["proposed_by"]
  if not by or by["actor_type"] == "user":
    return None
  actor: RawActor = {"type": normalise_actor_type(by["actor_type"]), "user_id": by.get("user_id"), "actor_label": by["label"]}
  return f"Föreslaget av: {format_actor_label(actor, user_labels)}"


def decision_details(r: DecisionReceipt, user_labels: UserLabels | None = None) -> list[str]:
  """decisionDetails: what was on offer, what was taken and on what basis, what was booked, and who proposed it."""
  booked, chosen = r["booked"], r["chosen"]
  details = [f"Gäller: {_subject(r['subject_kind'])}"] if booked and booked["voucher"] else []
  if r["candidates"]:
    sources = dict.fromkeys(labels.DECISION_SOURCE_LABELS[c["source"]] for c in r["candidates"])
    details.append(f"Förslag: {len(r['candidates'])} ({', '.join(sources)})")
  else:
    details.append("Inga förslag fanns")
  if chosen:
    accounts = f", konto {', '.join(chosen['accounts'])}" if chosen["accounts"] else ""
    details.append(f"Valt förslag: {labels.DECISION_SOURCE_LABELS[chosen['source']]}{accounts}")
  confidence = r["confidence"]
  if confidence["value"] is not None:
    whose = "Modellens egen säkerhet" if confidence["basis"] == "model_reported" else "Säkerhet"
    details.append(f"{whose}: {math.floor(confidence['value'] * 100 + 0.5)} %")
  if chosen and chosen["model"]:
    details.append(f"Modell: {chosen['model']}")
  if booked and booked["account"]:
    details.append(f"Bokfört konto: {booked['account']}")
  if booked and booked["changed_fields"]:
    details.append(f"Ändrade fält: {', '.join(labels.INBOX_FIELD_LABELS.get(f, f) for f in booked['changed_fields'])}")
  if proposer := _proposer(r, user_labels or {}):
    details.append(proposer)
  if r["agent_reason"]:
    details.append(f"Agentens motivering: {r['agent_reason']}")
  grant = parse_grant_policy_version(r["policy_version"]) if r["subject_kind"] == "operation" else None
  if grant:
    details.append(f"Bokfört utan godkännande av en person, enligt regel {grant.grant_id} version {grant.grant_version}")
  return [*details, *_approval_door_details(r), *_provenance_details(r)]


def _decided_by(r: DecisionReceipt) -> RawActor:
  by = r["decided_by"]
  return {"type": by["actor_type"], "user_id": by["user_id"], "actor_label": by["label"]}


def _decision_event(r: DecisionReceipt, user_labels: UserLabels) -> RawEvent:
  subject = _subject(r["subject_kind"])
  voucher = r["booked"]["voucher"] if r["booked"] else None
  return _event(
    "suggestion_log",
    "beslut",
    f"decision:{r['receipt_id']}",
    to_iso(r["decided_at"]) or "",
    f"decision.{r['outcome']}",
    _decision_event_label(r),
    voucher if voucher is not None else subject[0].upper() + subject[1:],
    # A click in the approval view is the person's decision; the key that carried it is named in the details.
    user_actor(r["decided_by"]["user_id"]) if _receipt_door(r) == "mcp_view" else _decided_by(r),
    decision_details(r, user_labels),
  )


def decision_events(receipts: Iterable[DecisionReceipt], user_labels: UserLabels | None = None) -> list[RawEvent]:
  """decisionEvents: one event per decision. The receipts that booked one voucher at one moment (a samlingsverifikat books many bank
  lines in one decision) become one event carrying their count."""
  names = user_labels or {}
  events: list[RawEvent] = []
  groups: dict[tuple[str, str], list[DecisionReceipt]] = {}
  for r in receipts:
    entry_id = r["booked"]["journal_entry_id"] if r["booked"] else None
    if entry_id:
      groups.setdefault((entry_id, r["decided_at"]), []).append(r)
    else:
      events.append(_decision_event(r, names))
  for group in groups.values():
    events.append(_decision_event(group[0], names) if len(group) == 1 else _batch_event(group, names))
  return events


def _batch_event(group: list[DecisionReceipt], user_labels: UserLabels) -> RawEvent:
  group = sorted(group, key=lambda r: root_collation_key(r["receipt_id"]))
  first = group[0]
  counts: dict[str, int] = {}
  for r in group:
    label = _decision_event_label(r)
    counts[label] = counts.get(label, 0) + 1
  details = [f"{len(group)} {labels.DECISION_SUBJECT_LABELS[first['subject_kind']]['many']} i en verifikation"]
  details += [f"{label}: {n}" for label, n in counts.items()]
  if proposer := _proposer(first, user_labels):
    details.append(proposer)
  # One approval and one insert: the rows share the operation's reason and the rules version.
  if first["agent_reason"]:
    details.append(f"Agentens motivering: {first['agent_reason']}")
  if first["rule_version"]:
    details.append(f"Regelversion: {first['rule_version']}")
  return _event(
    "suggestion_log",
    "beslut",
    f"decision:{first['receipt_id']}:batch",
    to_iso(first["decided_at"]) or "",
    "decision.batch",
    "Samlingsbeslut",
    first["booked"]["voucher"] if first["booked"] else None,
    _decided_by(first),
    details,
    count=len(group),
  )
