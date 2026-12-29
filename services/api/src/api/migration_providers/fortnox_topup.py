"""The nightly top-up from Fortnox, for the companies that turned it on (src/extensions/general/arcim-migration/lib/
fortnox-topup.ts). So far the side the connection shows, ported early for its switch and GET /status: what the two
extension_data rows hold and what a run came to. The night's run itself is a stub (PLAN 4.10).

Two rows per company, each with one writer: the setting (FORTNOX_TOPUP_KEY), which only the connection's route writes, and
the latest run (FORTNOX_TOPUP_RUN_KEY), which only the worker writes. A run that stopped outranks the setting until the
setting changes again (fortnox_topup_view), so the two never have to be written together.

Settings, runs, views and reasons are dicts under their TS keys, as extension_data stores them."""

import math
import time
from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.dates import js_date_parse
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.sie.job_contract import is_sie_job_unresolved
from api.sie.job_worker import get_sie_job

log = create_logger("extensions/arcim-migration/fortnox-topup")

FORTNOX_TOPUP_KEY: Final = "fortnox_topup"
FORTNOX_TOPUP_RUN_KEY: Final = "fortnox_topup_run"
FORTNOX_SIE_PROGRAM: Final = "Fortnox"
"""The #PROGRAM of a Fortnox SIE export, as the import of a year recorded it."""

_CLAIM_STALE_MS: Final = 20 * 60_000
"""A run claimed this long ago that never finished was ended from outside (the cron's time limit is 800 s)."""
FORTNOX_TOPUP_MAX_FAILURES: Final = 3
"""Failed nights in a row that stop the top-up."""

type Setting = dict[str, Any]
"""FortnoxTopupSetting: enabled, consentId (the Fortnox connection it fetches through), changedBy (while it is on, the
member the run acts as) and changedAt."""
type Reason = dict[str, str]
"""FortnoxTopupReason: code, message and, where there is one, message_en."""
type Run = dict[str, Any]
"""FortnoxTopupRun: settingChangedAt (the changedAt of the setting it ran under, compared as a token, never as a time),
startedAt, finishedAt (None while it goes on, or when it was ended from outside), outcome, added, skippedDuplicates,
skippedReversed, failures (failed nights in a row, this one included), reason and, on a run that left an import going when
it ended, importId."""

_OWN_REASONS: Final[dict[str, Reason]] = {
  "actor": {
    "code": "FORTNOX_TOPUP_ACTOR_CANNOT_BOOK",
    "message": "Den som slog på hämtningen kan inte längre bokföra i företaget. Slå på hämtningen igen för att fortsätta.",
    "message_en": "The person who turned the fetch on can no longer book in the company. Turn it on again to continue.",
  },
  "providerDown": {
    "code": "FORTNOX_TOPUP_PROVIDER_UNAVAILABLE",
    "message": "Fortnox svarade inte som väntat.",
    "message_en": "Fortnox did not answer as expected.",
  },
  "unfinished": {
    "code": "FORTNOX_TOPUP_UNFINISHED",
    "message": "Hämtningen hann inte bli klar.",
    "message_en": "The fetch did not finish in time.",
  },
  "importFailed": {
    "code": "FORTNOX_TOPUP_IMPORT_FAILED",
    "message": "Importen av de nya verifikationerna misslyckades. Den finns i importhistoriken.",
    "message_en": "The import of the new vouchers failed. It is in the import history.",
  },
  "unexpected": {"code": "FORTNOX_TOPUP_UNEXPECTED", "message": "Ett oväntat fel uppstod.", "message_en": "An unexpected error occurred."},
}
_REPEATED_SV: Final = "Hämtningen stoppades efter tre misslyckade nätter i rad."
_REPEATED_EN: Final = "The fetch was stopped after three failed nights in a row."


def _repeated(reason: Reason) -> Reason:
  """The reason of the third failed night in a row, which stops the top-up."""
  english = {"message_en": f"{reason['message_en']} {_REPEATED_EN}"} if reason.get("message_en") else {}
  return {"code": reason["code"], "message": f"{reason['message']} {_REPEATED_SV}", **english}


def _count(value: Any) -> Any:
  return value if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value) and value >= 0 else 0


def _texts(value: Mapping[str, Any], *keys: str) -> bool:
  return all(isinstance(value.get(key), str) for key in keys)


def parse_setting(value: Any) -> Setting | None:
  if not isinstance(value, dict) or not isinstance(value.get("enabled"), bool) or not _texts(value, "consentId", "changedBy", "changedAt"):
    return None
  return {key: value[key] for key in ("enabled", "consentId", "changedBy", "changedAt")}


def parse_run(value: Any) -> Run | None:
  if not isinstance(value, dict) or not _texts(value, "settingChangedAt", "startedAt"):
    return None
  if value.get("outcome") not in ("running", "added", "nothing_new", "failed", "stopped"):
    return None
  reason = value.get("reason")
  return {
    "settingChangedAt": value["settingChangedAt"],
    "startedAt": value["startedAt"],
    "finishedAt": value["finishedAt"] if _texts(value, "finishedAt") else None,
    "outcome": value["outcome"],
    **{key: _count(value.get(key)) for key in ("added", "skippedDuplicates", "skippedReversed", "failures")},
    "reason": reason if isinstance(reason, dict) and _texts(reason, "code", "message") else None,
    **({"importId": value["importId"]} if _texts(value, "importId") else {}),
  }


def fortnox_topup_view(setting: Setting | None, run: Run | None) -> dict[str, Any] | None:
  """What the connection shows, `{consentId, enabled, lastRun}`, and the one reading of whether the top-up is on: the
  setting is on and no run has stopped it since it was turned on. A run under an earlier version of the setting belongs to
  an earlier choice."""
  if setting is None:
    return None
  last_run = run if setting["enabled"] and run and run["settingChangedAt"] == setting["changedAt"] else None
  return {"consentId": setting["consentId"], "enabled": setting["enabled"] and (last_run is None or last_run["outcome"] != "stopped"), "lastRun": last_run}


def append_counts(job: Mapping[str, Any]) -> dict[str, Any]:
  """What the vouchers of a completed append job came to: added and skippedDuplicates."""
  result = job.get("job_result") or {}
  append = (result.get("details") or {}).get("append") or {}
  added = append["added"] if append.get("added") is not None else result.get("journalEntriesCreated")
  return {"added": _count(added), "skippedDuplicates": _count(append.get("possibleDuplicatesSkipped"))}


async def settled_run(session: AsyncSession, company_id: str, run: Run, now: float) -> Run:
  """A run as it ended, once what it left behind has: an import it left going reads as what that import came to, and a run
  ended from outside before it finished is a failed night; the third failed night in a row is a stop. A run still going, or
  an import whose state cannot be read now, is left as it is. `failures` of a run left going is the count before it, so a
  night whose import fails later still counts."""
  if run["outcome"] != "running":
    return run

  def failed(reason: Reason) -> Run:
    failures = run["failures"] + 1
    if failures < FORTNOX_TOPUP_MAX_FAILURES:
      return {**run, "outcome": "failed", "failures": failures, "reason": reason}
    return {**run, "outcome": "stopped", "failures": failures, "reason": _repeated(reason)}

  if run["finishedAt"] is None:
    started_at = js_date_parse(run["startedAt"])
    return failed(_OWN_REASONS["unfinished"]) if started_at is not None and now - started_at >= _CLAIM_STALE_MS else run
  if not run.get("importId"):
    return run
  try:
    async with session.begin_nested():
      job = await get_sie_job(session, {"company_id": company_id, "id": run["importId"]})
  except Exception as error:
    # Read again next time; until then the run shows as going.
    log.warn("fortnox top-up import state unreadable", {"companyId": company_id, "reason": str(error)})
    return run
  if job is None or is_sie_job_unresolved(job["job_state"]):
    return run
  if job["job_state"] == "failed":
    return failed(_OWN_REASONS["importFailed"])
  counts = append_counts(job)
  added = run["added"] + counts["added"]
  return {
    **run,
    "outcome": "added" if added > 0 else "nothing_new",
    "added": added,
    "failures": 0,
    "skippedDuplicates": run["skippedDuplicates"] + counts["skippedDuplicates"],
  }


async def read_fortnox_topup(settings: Any, session: AsyncSession, company_id: str) -> dict[str, Any] | None:
  """The connection's top-up for the status route (`settings` is the extension's), or None when it was never turned on."""
  setting = parse_setting(await settings.get(FORTNOX_TOPUP_KEY))
  run = parse_run(await settings.get(FORTNOX_TOPUP_RUN_KEY))
  # Settled first: a run that ended in a stop turns the switch off.
  return fortnox_topup_view(setting, await settled_run(session, company_id, run, time.time() * 1000) if setting and run else None)


async def run_fortnox_topups(session: AsyncSession, *, deadline: int, hard_deadline: int) -> dict[str, Any]:
  """runFortnoxTopups: every company whose top-up is on and due, the longest waiting first, starting none after `deadline`
  and cutting the one in flight at `hard_deadline` (epoch ms). Answers the FortnoxTopupSweepResult counts."""
  raise PortStub("src/extensions/general/arcim-migration/lib/fortnox-topup.ts:runFortnoxTopups")
