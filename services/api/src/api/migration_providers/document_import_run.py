"""The latest underlag run, kept for the page that started it (port of
src/extensions/general/arcim-migration/lib/document-import-run.ts, ported early by import_export.api.02).

The import runs as a chain of time-budgeted slices driven by the browser. Each real slice is folded into one summary per
company in extension_data, so the connections list can say after a reload what the latest run found, linked and left,
and whether it reached the end of the provider's list (crm#1410). One summary, not a history: a run that starts from
the top replaces it, and a slice joins it when it starts where the summary stopped, so no file is counted twice.

The server owns that point for the run's own tab (crm#1581): every answer carries the run id (its startedAt), the tab
sends it back, and a slice of that run starts at the saved point even when the tab lost the last answer and sends an
earlier cursor. A tab still looping on an older run sends the older id: it neither moves nor joins the newer run, which
would otherwise skip the files in between.

The summary also says who drives the run: the server continues one its tab left silent, one driver at a time. Whoever
answered the latest slice keeps driving, and the other side takes over only once the run has stalled.

Summaries and slices are dicts under their TS keys, as extension_data stores them.
"""

import math
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final, Literal, NotRequired, TypedDict

from api.auth.dates import js_date_parse
from api.common.js_json import utf16_sort_key

DOCUMENT_IMPORT_RUN_KEY: Final = "document_import_run"
"""extension_data key, per company, under the arcim-migration extension."""

_MAX_UNMATCHED_SAMPLES: Final = 20

type Summary = dict[str, Any]
"""DocumentImportRunSummary: provider, startedAt, updatedAt (the latest slice's answer), complete, the counts, lockedPeriods,
unmatchedSamples, unreachableSources, nextCursor and, on newer rows, needsReconnect, driver, consentId, lease
({owner, until}), serverFailures and serverRetryAt."""


class DocumentImportSliceSource(TypedDict):
  """Who folds a slice in, against which connection, and for which run (the run's startedAt)."""

  driver: Literal["browser", "server"]
  consentId: NotRequired[str]
  run: NotRequired[str | None]


def _moment(value: Any) -> float:
  """Date.parse: milliseconds, NaN when unreadable (every comparison with it is false)."""
  parsed = js_date_parse(value) if isinstance(value, str) else None
  return math.nan if parsed is None else float(parsed)


def _now() -> float:
  return time.time() * 1000


def _now_iso() -> str:
  return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _after(a: str, b: str) -> bool:
  return utf16_sort_key(a) > utf16_sort_key(b)


def without_server_hold(summary: Summary) -> Summary:
  """The summary without what a server worker keeps on it while it drives: an answered slice, or a refusal, starts the
  server's count over."""
  return {key: value for key, value in summary.items() if key not in ("lease", "serverFailures", "serverRetryAt")}


def continuation_cursor(saved: Mapping[str, Any] | None, provider: str, cursor: str | None) -> str | None:
  """Where a continuation slice starts: the cursor the tab sent, or the point the saved run already reached when that is
  further. A new run (no cursor), a finished run or another provider's keeps the tab's cursor. Only for the tab's own
  run: the route checks the run id it sends back."""
  if cursor is None or not saved or saved["complete"] or saved["provider"] != provider or saved["nextCursor"] is None:
    return cursor
  return saved["nextCursor"] if _after(saved["nextCursor"], cursor) else cursor


def _continues_run(previous: Summary | None, provider: str, cursor: str | None, run: str | None) -> bool:
  """A slice joins the unfinished run of its provider when it starts exactly where the run stopped. The run's own chain
  may also start past that point: an earlier slice answered but its fold was not stored, so its files are linked and
  only their counts are missing."""
  if cursor is None or previous is None or previous["complete"] or previous["provider"] != provider or previous["nextCursor"] is None:
    return False
  return cursor == previous["nextCursor"] or (run is not None and run == previous["startedAt"] and _after(cursor, previous["nextCursor"]))


_FOLDED: Final = ("scanned", "linked", "skipped", "unmatched", "failed", "locked")


def fold_document_import_slice(
  previous: Summary | None, slice_: Mapping[str, Any], cursor: str | None, at: str, source: DocumentImportSliceSource | None = None
) -> Summary | None:
  """The summary after one more slice, or None when the slice is not part of the recorded run: a dry run, or one that
  does not continue it."""
  source = source or {"driver": "browser"}
  if slice_["dryRun"]:
    return None
  continues = _continues_run(previous, slice_["provider"], cursor, source.get("run"))
  if cursor is not None and not continues:
    return None
  base: Summary = previous if continues and previous is not None else {}

  # A refusal holds until a reconnect; an error is the answer of the slice that met it only. Every slice lists every
  # source again, so a later slice that got through must not keep the earlier error.
  unreachable = {entry["scope"]: entry for entry in base.get("unreachableSources", []) if entry["reason"] != "error"}
  for entry in slice_["unreachableSources"]:
    unreachable[entry["scope"]] = entry
  consent_id = source.get("consentId") or base.get("consentId")

  return {
    "provider": slice_["provider"],
    "startedAt": base.get("startedAt", at),
    "updatedAt": at,
    "complete": not slice_["partial"],
    "total": slice_["total"],
    **{field: base.get(field, 0) + slice_[field] for field in _FOLDED},
    "lockedPeriods": sorted({*base.get("lockedPeriods", []), *slice_["lockedPeriods"]}),
    "unmatchedSamples": [*base.get("unmatchedSamples", []), *slice_["unmatchedSamples"]][:_MAX_UNMATCHED_SAMPLES],
    "unreachableSources": list(unreachable.values()),
    "nextCursor": slice_["nextCursor"] if slice_["partial"] else None,
    # A slice that answered got through: the connection works again.
    "needsReconnect": False,
    "driver": source["driver"],
    **({"consentId": consent_id} if consent_id else {}),
  }


def mark_document_import_needs_reconnect(previous: Summary | None, provider: str, cursor: str | None, at: str, run: str | None = None) -> Summary | None:
  """The summary after a slice the provider refused outright, or None when that slice is not part of the recorded run. A
  run it continues keeps its counts and resume point; a run that could not even start replaces the summary with an
  empty one that says so."""
  if previous is not None and _continues_run(previous, provider, cursor, run):
    return {**without_server_hold(previous), "updatedAt": at, "needsReconnect": True}
  if cursor is not None:
    return None
  return {
    "provider": provider,
    "startedAt": at,
    "updatedAt": at,
    "complete": False,
    "total": 0,
    **dict.fromkeys(_FOLDED, 0),
    "lockedPeriods": [],
    "unmatchedSamples": [],
    "unreachableSources": [],
    "nextCursor": None,
    "needsReconnect": True,
  }


def _is_number(value: Any) -> bool:
  return isinstance(value, int | float) and not isinstance(value, bool)


def _is_lease(value: Any) -> bool:
  return isinstance(value, dict) and isinstance(value.get("owner"), str) and isinstance(value.get("until"), str)


def parse_document_import_run(value: Any) -> Summary | None:
  """A stored value as a summary, or None when it is not one."""
  if not isinstance(value, dict):
    return None

  def optional(key: str, holds: bool) -> bool:
    return key not in value or holds

  valid = (
    all(isinstance(value.get(key), str) for key in ("provider", "startedAt", "updatedAt"))
    and isinstance(value.get("complete"), bool)
    and all(_is_number(value.get(field)) for field in ("total", *_FOLDED))
    and all(isinstance(value.get(key), list) for key in ("lockedPeriods", "unmatchedSamples", "unreachableSources"))
    and "nextCursor" in value
    and (value["nextCursor"] is None or isinstance(value["nextCursor"], str))
    and optional("needsReconnect", isinstance(value.get("needsReconnect"), bool))
    and optional("driver", value.get("driver") in ("browser", "server"))
    and optional("consentId", isinstance(value.get("consentId"), str))
    and optional("lease", _is_lease(value.get("lease")))
    and optional("serverFailures", _is_number(value.get("serverFailures")))
    and optional("serverRetryAt", isinstance(value.get("serverRetryAt"), str))
  )
  return value if valid else None


DOCUMENT_IMPORT_RUN_STALL_MS: Final = 10 * 60_000
"""An unfinished run whose latest slice answered longer ago than this is no longer moving."""

DOCUMENT_IMPORT_SERVER_WINDOW_MS: Final = 14 * 24 * 60 * 60_000
"""The server continues a run only this long after its latest slice answered: one silent for longer was left, not
interrupted."""

DOCUMENT_IMPORT_SERVER_MAX_FAILURES: Final = 5
"""Failed server attempts in a row after which the run waits for a person."""


class DocumentImportRunFacts(TypedDict):
  connection: dict[str, Any] | None
  """`{id, createdAt}` of the accepted connection the run reads, or None when it has none or several could be meant."""
  ledgerImportedAt: str | None
  """When the company's latest completed ledger (SIE) import landed."""


def document_import_run_connection[T: Mapping[str, Any]](summary: Summary, accepted_consents: Sequence[T]) -> T | None:
  """The accepted connection a run reads: the one it recorded, or, for a run recorded before it said, the company's only
  accepted connection of its provider."""
  same_provider = [c for c in accepted_consents if c["provider"] == summary["provider"]]
  if summary.get("consentId"):
    return next((c for c in same_provider if c["id"] == summary["consentId"]), None)
  return same_provider[0] if len(same_provider) == 1 else None


def document_import_run_facts(
  summary: Summary, accepted_consents: Sequence[Mapping[str, Any]], latest_ledger_import: Mapping[str, Any] | None
) -> DocumentImportRunFacts:
  """The facts a run is judged on: one reading for the worker, the import route and /status."""
  connection = document_import_run_connection(summary, accepted_consents)
  landed = None
  if latest_ledger_import:
    # Rows from before imported_at existed landed when they were created.
    landed = latest_ledger_import["imported_at"] or latest_ledger_import["created_at"]
  return {"connection": {"id": connection["id"], "createdAt": connection["createdAt"]} if connection else None, "ledgerImportedAt": landed}


def document_import_run_started_after(run: Mapping[str, Any], not_before: Sequence[str | None]) -> bool:
  """The run started after every moment in `not_before`: the sweep skips every file up to the cursor, so a run is
  continued only while those files are the ones it saw. A missing or unreadable moment holds nothing back."""
  started_at = _moment(run["startedAt"])
  return not any(isinstance(at, str) and _moment(at) > started_at for at in not_before)


def document_import_run_still_current(summary: Summary, facts: DocumentImportRunFacts) -> bool:
  connection = facts["connection"]
  return connection is not None and document_import_run_started_after(summary, [connection["createdAt"], facts["ledgerImportedAt"]])


def _lease_held(summary: Summary, now: float) -> bool:
  return "lease" in summary and _moment(summary["lease"]["until"]) > now


def _silent_for(summary: Summary, now: float) -> float:
  return now - _moment(summary["updatedAt"])


def _retry_waits(summary: Summary, now: float) -> bool:
  return bool(summary.get("serverRetryAt")) and _moment(summary["serverRetryAt"]) > now


def _server_may_continue(summary: Summary, now: float) -> bool:
  """Unfinished, not waiting on a person, and recent enough for the server to carry on."""
  return (
    not summary["complete"]
    and summary.get("needsReconnect") is not True
    and bool(summary["nextCursor"])
    and _silent_for(summary, now) <= DOCUMENT_IMPORT_SERVER_WINDOW_MS
    and summary.get("serverFailures", 0) < DOCUMENT_IMPORT_SERVER_MAX_FAILURES
  )


def document_import_continues_on_server(summary: Summary, now: float, facts: DocumentImportRunFacts) -> bool:
  """The server carries the run on if it stops moving: the page can say so."""
  return _server_may_continue(summary, now) and document_import_run_still_current(summary, facts)


def document_import_server_may_claim(summary: Summary, now: float) -> bool:
  """The server may take the run now, before the facts are looked up: it drove the latest slice, or the tab left the run
  silent past the stall mark. Not while another worker holds it, nor before a failed attempt's retry time."""
  if not _server_may_continue(summary, now) or _lease_held(summary, now) or _retry_waits(summary, now):
    return False
  return summary.get("driver") == "server" or _silent_for(summary, now) > DOCUMENT_IMPORT_RUN_STALL_MS


def document_import_driven_by_server(summary: Summary, now: float | None = None) -> bool:
  """The server is driving the run, so a tab must not start a second chain on it: a worker holds it, or the server
  answered its latest slice moments ago. A run it stopped trying, or waits to retry, is the tab's again."""
  now = _now() if now is None else now
  if summary["complete"] or summary.get("needsReconnect") is True:
    return False
  if _lease_held(summary, now):
    return True
  if _retry_waits(summary, now):
    return False
  return (
    summary.get("driver") == "server"
    and summary.get("serverFailures", 0) < DOCUMENT_IMPORT_SERVER_MAX_FAILURES
    and _silent_for(summary, now) <= DOCUMENT_IMPORT_RUN_STALL_MS
  )


def document_import_run_status(summary: Summary, now: float | None = None, facts: DocumentImportRunFacts | None = None) -> Summary:
  """The summary as the page shows it, judged against the server's clock: `stalled` (unfinished, silent, and no worker
  holds it) and `continuesOnServer`, which needs the facts."""
  now = _now() if now is None else now
  return {
    **summary,
    "stalled": not summary["complete"] and not _lease_held(summary, now) and _silent_for(summary, now) > DOCUMENT_IMPORT_RUN_STALL_MS,
    "continuesOnServer": facts is not None and document_import_continues_on_server(summary, now, facts),
  }


async def read_document_import_run(settings: Any) -> Summary | None:
  """The stored summary (`settings` is the extension's), or None when there is none (or it is not one)."""
  return parse_document_import_run(await settings.get(DOCUMENT_IMPORT_RUN_KEY))


async def record_document_import_slice(
  settings: Any, slice_: Mapping[str, Any], cursor: str | None, source: DocumentImportSliceSource | None = None, *, at: str | None = None
) -> Summary | None:
  """Fold one answered slice into the stored summary; None when the slice was not part of the recorded run."""
  summary = fold_document_import_slice(await read_document_import_run(settings), slice_, cursor, at or _now_iso(), source)
  if summary:
    await settings.set(DOCUMENT_IMPORT_RUN_KEY, summary)
  return summary


async def record_document_import_needs_reconnect(settings: Any, provider: str, cursor: str | None, run: str | None = None, *, at: str | None = None) -> None:
  """Mark the stored run as waiting for a reconnect (mark_document_import_needs_reconnect)."""
  summary = mark_document_import_needs_reconnect(await read_document_import_run(settings), provider, cursor, at or _now_iso(), run)
  if summary:
    await settings.set(DOCUMENT_IMPORT_RUN_KEY, summary)
