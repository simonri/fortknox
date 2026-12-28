"""The behandlingshistorik's import and migration events: company resets, SIE imports and bank files (from
src/lib/reports/behandlingshistorik.ts)."""

import math
from collections.abc import Mapping
from typing import Any

from api.common.js_json import js_number
from api.reports.behandlingshistorik_types import BehandlingshistorikSource
from api.reports.behandlingshistorik_values import (
  RawActor,
  RawEvent,
  Row,
  instant,
  normalise_actor_type,
  num_of,
  system_actor,
  text_of,
  to_iso,
  truncate,
  user_actor,
)

UNDO_STORNO = "importerade verifikationer makulerade med vändningsverifikationer (storno)"
"""What a durable undo does to the ledger: a vändningsverifikation for each imported verifikat. Nothing is deleted."""


def _event(
  source: BehandlingshistorikSource,
  id_: str,
  occurred_at: str,
  code: str,
  event: str,
  *,
  object_: str | None = None,
  actor: RawActor,
  details: list[str] | None = None,
) -> RawEvent:
  return {
    "id": id_,
    "occurred_at": occurred_at,
    "category": "import",
    "code": code,
    "event": event,
    "object": object_,
    "actor": actor,
    "details": details or [],
    "source": source,
    "count": 1,
  }


def migration_reset_event(row: Row, company_id: str) -> RawEvent:
  details = [f"Skäl: {truncate(row['reason'])}"] if row["reason"] else []
  counts = row["source_counts"]
  if parts := [f"{key}: {js_number(n)}" for key, value in counts.items() if (n := num_of(value)) is not None] if isinstance(counts, dict) else []:
    details.append(f"Omfattning: {truncate(', '.join(parts))}")
  code, event = "migration.reset_started", "Nytt bokföringsunderlag startat efter återställning"
  if row["source_company_id"] == company_id:
    code, event = "migration.reset_archived", "Bokföringen arkiverad inför ny migrering"
  return _event("migration_reset", f"reset:{row['id']}", instant(row, "created_at"), code, event, actor=user_actor(row["actor_id"]), details=details)


def bank_file_import_event(row: Row) -> RawEvent:
  failed = row["status"] == "failed"
  details = [f"Format: {row['file_format']}"] if row["file_format"] else []
  if row["transaction_count"] is not None:
    duplicates = f", {row['duplicate_count']} dubbletter" if row["duplicate_count"] else ""
    details.append(f"{row['imported_count'] or 0} av {row['transaction_count']} transaktioner importerade{duplicates}")
  if row["date_from"] and row["date_to"]:
    details.append(f"Kontoutdrag: {row['date_from']} till {row['date_to']}")
  if failed and row["error_message"]:
    details.append(f"Fel: {truncate(row['error_message'])}")
  code, event = ("bank_file_import.failed", "Bankfilsimport misslyckades") if failed else ("bank_file_import.completed", "Bankfil importerad")
  return _event(
    "bank_file_import",
    f"bankfile:{row['id']}",
    instant(row, "created_at"),
    code,
    event,
    object_=row["filename"],
    actor=user_actor(row["user_id"]),
    details=details,
  )


# ── sie_imports ─────────────────────────────────────────────────────────


def sie_import_events(row: Row) -> list[RawEvent]:
  """sieImportEvents: the events of one sie_imports row. A durable job (job_state set) is read from its job; its status and
  replaced_at lag behind, so they describe a legacy import only."""
  if not row.get("job_state"):
    return _legacy_events(row)
  return _repair_events(row) if row.get("job_kind") == "duplicate_repair" else _job_events(row)


def _sie_event(row: Row, suffix: str, occurred_at: str, code: str, event: str, actor: RawActor, details: list[str] | None = None) -> RawEvent:
  return _event("sie_import", f"sie:{row['id']}{suffix}", occurred_at, code, event, object_=row["filename"], actor=actor, details=details)


def _fiscal_year(row: Row) -> list[str]:
  start, end = row["fiscal_year_start"], row["fiscal_year_end"]
  return [f"Räkenskapsår: {start} till {end}"] if start and end else []


def _file_details(row: Row) -> list[str]:
  details = [f"Filtyp: SIE{row['sie_type']}"] if row["sie_type"] is not None else []
  details += _fiscal_year(row)
  accounts, transactions = row["accounts_count"], row["transactions_count"]
  if accounts is not None or transactions is not None:
    details.append(f"{accounts or 0} konton, {transactions or 0} transaktioner")
  return details


def _imported(row: Row, details: list[str], *, completed: bool, failed: bool) -> RawEvent:
  if failed and row["error_message"]:
    details = [*details, f"Fel: {truncate(row['error_message'])}"]
  code, event = "sie_import.started", "SIE-import påbörjad"
  if completed:
    code, event = "sie_import.completed", "SIE-fil importerad"
  elif failed:
    code, event = "sie_import.failed", "SIE-import misslyckades"
  at = instant(row, "imported_at" if completed and row["imported_at"] else "created_at")
  return _sie_event(row, "", at, code, event, user_actor(row["user_id"]), details)


def _job_events(row: Row) -> list[RawEvent]:
  state, undone = row["job_state"], row["job_state"] == "undone"
  details = _file_details(row)
  undone_at = to_iso(row.get("undone_at")) if undone else None
  if undone and not undone_at:
    details.append(f"Senare ångrad: {UNDO_STORNO}. Tidpunkten för ångringen finns inte registrerad.")
  elif not undone and row.get("job_phase") == "undo":
    details.append("Ångring pågår: importerade verifikationer makuleras med vändningsverifikationer (storno)")
  # An undo keeps imported_at, so an undone import that had completed still reads as imported first.
  events = [_imported(row, details, completed=state == "completed" or bool(row["imported_at"]), failed=state == "failed")]
  if undone_at:
    # request_sie_import_undo records who asked and the credential.
    undo_type = row.get("undo_actor_type")
    actor: RawActor = {
      "type": normalise_actor_type(undo_type),
      "user_id": row["user_id"] if row.get("execution_actor_id") is None else row["execution_actor_id"],
      "actor_label": row.get("undo_actor_label") if undo_type else None,
    }
    events.append(_sie_event(row, ":undone", undone_at, "sie_import.undone", f"SIE-import ångrad ({UNDO_STORNO})", actor))
  if undone and (removal := row.get("support_removal")):
    events.append(_removal_event(row, removal))
  return events


def _legacy_events(row: Row) -> list[RawEvent]:
  # The legacy undo and reset_fiscal_year set status 'undone' and replaced_at: the import did complete, and its verifikationer were
  # later deleted (the deletions carry their own audit rows).
  undone = row["status"] == "undone"
  events = [_imported(row, _file_details(row), completed=undone or row["status"] == "completed", failed=row["status"] == "failed")]
  if row["replaced_at"]:
    code, event = "sie_import.replaced", "SIE-import ersatt av ny import"
    if undone:
      code, event = "sie_import.undone", "SIE-import ångrad (importerade verifikationer raderade)"
    events.append(_sie_event(row, ":replaced", instant(row, "replaced_at"), code, event, user_actor(row["user_id"])))
  return events


def _repair_events(row: Row) -> list[RawEvent]:
  """A reviewed duplicate repair is not an import: it posts a vändningsverifikation for each approved duplicate an older import left.
  job_state 'undone' is the repair done; 'completed' with the outcome 'stopped' one stopped before every pair was reversed."""
  done = row["job_state"] == "undone"
  stopped = row["job_state"] == "completed" and row.get("repair_outcome") == "stopped"
  ended_at = to_iso(row.get("undone_at")) if done else to_iso(row.get("repair_stopped_at")) if stopped else None
  details = _fiscal_year(row)
  if row["transactions_count"] is not None:
    details.append(f"Dubbla verifikationer att makulera: {row['transactions_count']}")
  if done and not ended_at:
    details.append("Slutförd: dubbletterna makulerade med vändningsverifikationer (storno). Tidpunkten finns inte registrerad.")
  repair, actor = "Granskad rättelse av dubbla SIE-verifikationer", user_actor(row["user_id"])
  events = [
    _event(
      "sie_import",
      f"sie:{row['id']}",
      instant(row, "created_at"),
      "sie_import.repair_started",
      f"{repair} påbörjad",
      actor=actor,
      details=details,
    )
  ]
  if ended_at:
    suffix, code, event = "stopped", "sie_import.repair_stopped", f"{repair} avbruten"
    if done:
      event = f"{repair} slutförd (dubbletterna makulerade med vändningsverifikationer)"
      suffix, code = "repaired", "sie_import.repair_completed"
    events.append(_event("sie_import", f"sie:{row['id']}:{suffix}", ended_at, code, event, actor=actor))
  return events


# ── support's removal of an undone import (support_remove_undone_sie_import) ─


def _voucher_range(series: str, numbers: Mapping[str, Any]) -> str:
  """ "A1-A400", or "A7" for one number."""
  first, last = f"{series}{js_number(numbers['from'])}", f"{series}{js_number(numbers['to'])}"
  return first if first == last else f"{first}-{last}"


def _removal_event(row: Row, removal: Mapping[str, Any]) -> RawEvent:
  """The undone import's verifikat and stornos were deleted, and per series the replacement import was renumbered to the previous
  system's numbers or the freed numbers explained as a gap."""
  removed = ", ".join(_voucher_range(plan["series"], numbers) for plan in removal["series"] for numbers in plan["removed_numbers"])
  imported, stornos = js_number(removal["imported_verifikat"] or 0), js_number(removal["stornos"] or 0)
  details = [f"Raderade: {imported} importerade verifikationer och {stornos} vändningsverifikationer{f' ({removed})' if removed else ''}"]
  for plan in removal["series"]:
    series, was, now = plan["series"], plan["renumbered_from"], plan["renumbered_to"]
    if plan["mode"] == "renumber" and plan["renumbered"] > 0 and was and now:
      ranges = f"{_voucher_range(series, was)} omnumrerade till {_voucher_range(series, now)}"
      details.append(f"Serie {series}: {ranges}, det tidigare systemets nummer")
    elif plan["mode"] == "gap_explanations" and plan["gap_explanations"]:
      gaps = ", ".join(_voucher_range(series, {"from": gap["gap_start"], "to": gap["gap_end"]}) for gap in plan["gap_explanations"])
      details.append(f"Serie {series}: inte omnumrerad, de borttagna numren är förklarade som lucka ({gaps})")
  if removal["reason"]:
    details.append(f"Skäl: {removal['reason']}")
  event = "Ångrad SIE-import borttagen ur bokföringen av support"
  return _sie_event(row, ":removed", instant(removal, "removed_at"), "sie_import.removed", event, system_actor(removal["actor_label"]), details)


def with_repair_outcome(row: Row) -> dict[str, Any]:
  """withRepairOutcome: the row with a stopped repair's outcome and stop time, and a support removal's receipt, read from its
  job_result."""
  rest = {key: value for key, value in row.items() if key != "job_result"}
  job_result = row.get("job_result")
  result = job_result if isinstance(job_result, dict) else {}
  outcome, stopped_at = result.get("repairOutcome"), result.get("stoppedAt")
  return {
    **rest,
    "repair_outcome": outcome if isinstance(outcome, str) else None,
    "repair_stopped_at": stopped_at if isinstance(stopped_at, str) else None,
    "support_removal": _read_removal(result.get("support_removal")),
  }


def _record(value: Any) -> dict[str, Any]:
  return value if isinstance(value, dict) else {}


def _records(value: Any) -> list[dict[str, Any]]:
  return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _finite(value: Any) -> float | None:
  number = num_of(value)
  return number if number is not None and math.isfinite(number) else None


def _range(value: Any) -> dict[str, float] | None:
  first, last = _finite(_record(value).get("from")), _finite(_record(value).get("to"))
  return None if first is None or last is None else {"from": first, "to": last}


def _read_removal(value: Any) -> dict[str, Any] | None:
  """The removal receipt as stored, None when the import was never removed or the receipt is unreadable."""
  raw = _record(value)
  if not text_of(raw.get("removed_at")):
    return None
  removed = _record(raw.get("removed"))
  return {
    "removed_at": raw["removed_at"],
    "fiscal_period_id": text_of(_record(raw.get("fiscal_period")).get("id")),
    "imported_verifikat": _finite(removed.get("imported_verifikat")),
    "stornos": _finite(removed.get("stornos")),
    "reason": text_of(raw.get("reason")),
    "actor_label": text_of(raw.get("actor_label")),
    "series": [
      {
        "series": plan["series"],
        "mode": text_of(plan.get("mode")),
        "removed_numbers": [numbers for item in _records(plan.get("removed_numbers")) if (numbers := _range(item))],
        "renumbered": _finite(plan.get("renumbered")) or 0,
        "renumbered_from": _range(plan.get("renumbered_from")),
        "renumbered_to": _range(plan.get("renumbered_to")),
        "gap_explanations": [
          {"gap_start": gap["gap_start"], "gap_end": gap["gap_end"]}
          for gap in _records(plan.get("gap_explanations"))
          if _finite(gap.get("gap_start")) is not None and _finite(gap.get("gap_end")) is not None
        ],
      }
      for plan in _records(raw.get("series"))
      if text_of(plan.get("series"))
    ],
  }
