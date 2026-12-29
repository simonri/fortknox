"""The nightly top-up from Fortnox (port of src/extensions/general/arcim-migration/lib/fortnox-topup.ts). A company that
keeps booking in Fortnox for a while after it moved its books here turns it on on its Fortnox connection, and every night
the SIE file of each year it imported from Fortnox is fetched again and only the vouchers the books do not hold yet are
added. Off until someone turns it on; nothing goes back to Fortnox.

Nothing here books anything itself. Each year's file goes through the append every other door uses (submit_sie_job with
onExistingPeriod "append"): its plan gives every voucher a verdict, the job writes the new ones, voucher numbers continue
per series, and the night's vouchers of a year are an import batch of their own that is undone alone. No posted entry
changes.

Which years: appendable_sie_years with the Fortnox program. What the books received from Fortnox and reversed since, by
storno or by undoing its import, is left out of the night's file (without_source_vouchers): the append matches posted
entries only, so it would come back every night after every storno.

Stopping. A refusal answers the same the next night (a changed voucher, an #IB that differs, a voucher behind the lock
date, no open year left, a connection Fortnox refuses, a member who can no longer book): the top-up stops at once, keeps
why, and the connection says so until someone turns it on again. Anything else is tried again the next night, and the third
such night in a row stops it too. What a run added before it stopped stands.

Two extension_data rows per company, each with one writer: the setting (FORTNOX_TOPUP_KEY), which only the connection's
route writes, and the latest run (FORTNOX_TOPUP_RUN_KEY), which only the worker writes. A run that stopped outranks the
setting until the setting changes again (fortnox_topup_view), so the two never have to be written together.

The run acts as the member who turned it on: the import is theirs, and it stops once they can no longer book. Each write was
a request of its own in Accounted; here each is committed as it lands, and no transaction is held open while Fortnox is
asked or an import is waited for.

Settings, runs, views and reasons are dicts under their TS keys, as extension_data stores them."""

import asyncio
import math
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Set
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, NamedTuple
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_data import BAS_REFERENCE
from api.auth.dates import js_date_parse
from api.auth.invoicer_role import is_bookkeeping_writer_role
from api.common.dates import today_iso_stockholm
from api.common.execution_budget import ExecutionBudgetExceeded, with_execution_deadline
from api.common.js_error import js_trim
from api.common.js_json import js_stringify
from api.common.js_regex import js_re
from api.common.logger import create_logger
from api.common.structured_errors import get_error_entry
from api.common.user_facing import user_facing_code
from api.companies.company_access import read_live_membership
from api.migration_providers.consent_resolution import resolve_consent
from api.migration_providers.provider_errors import ConsentResolutionError, ProviderCallError, classify_provider_error, is_provider_refusal
from api.migration_providers.sie_fetcher import FiscalYearSelectionError, fetch_provider_sie_files
from api.sie import service as sie_service
from api.sie.append import SIEAppendYear, appendable_sie_years
from api.sie.import_jobs import SIEJobDatabaseError, SIEJobValidationError
from api.sie.import_lookup import load_mappings
from api.sie.job_contract import is_sie_job_unresolved
from api.sie.job_submission import accepts_sie_jobs
from api.sie.job_worker import get_sie_job, runs_sie_jobs
from api.sie.parser import parse_sie_file
from api.sie.preview_mappings import suggest_sie_mappings

log = create_logger("extensions/arcim-migration/fortnox-topup")

_EXTENSION_ID: Final = "arcim-migration"
FORTNOX_TOPUP_KEY: Final = "fortnox_topup"
FORTNOX_TOPUP_RUN_KEY: Final = "fortnox_topup_run"
FORTNOX_SIE_PROGRAM: Final = "Fortnox"
"""The #PROGRAM of a Fortnox SIE export, as the import of a year recorded it."""

_DUE_AFTER_MS: Final = 12 * 3_600_000
"""A company's run is due again after this, so the second cron of the same night finds nothing to do."""
_CLAIM_STALE_MS: Final = 20 * 60_000
"""A run claimed this long ago that never finished was ended from outside (the cron's time limit is 800 s)."""
FORTNOX_TOPUP_MAX_FAILURES: Final = 3
"""Failed nights in a row that stop the top-up."""
_COMPANY_BUDGET_MS: Final = 5 * 60_000
"""The most one company's run takes, its imports included."""
_IMPORT_RESERVE_MS: Final = 60_000
"""Kept free of the provider calls for the imports after them."""
_JOB_POLL_MS: Final = 3_000
"""How often a run reads an import of its own that another worker carries."""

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


class TopupStop(Exception):
  """A reason the run found on its way: it stops the top-up."""

  def __init__(self, reason: Reason) -> None:
    super().__init__(reason["message"])
    self.reason = reason


def _registry_reason(code: str) -> Reason:
  """The registry's sentence for a code, in both languages."""
  entry = get_error_entry(code)
  return {"code": code, "message": entry.message_sv, "message_en": entry.message_en} if entry else {**_OWN_REASONS["unexpected"], "code": code}


def _error_reason(code: str, error: Exception) -> Reason:
  """An error's own sentence when its author wrote it for the reader (an append refusal names the vouchers), else the
  registry's for its code. English is the registry's for the code; the generic VALIDATION_ERROR has none worth more than the
  Swedish sentence itself."""
  if not user_facing_code(error):
    return _registry_reason(code)
  entry = None if code == "VALIDATION_ERROR" else get_error_entry(code)
  return {"code": code, "message": str(error), **({"message_en": entry.message_en} if entry and entry.message_en else {})}


_REFUSING_DATABASE_CODES: Final = frozenset(
  {
    "SIE_IMPORT_PERIOD_LOCKED",
    "SIE_IMPORT_PERIOD_HAS_OPENING_BALANCE",
    "SIE_IMPORT_PERIOD_ALREADY_IMPORTED",
    "SIE_IMPORT_APPEND_NO_BASE",
    "SIE_IMPORT_HAS_LIVE_APPEND",
    "SIE_IMPORT_HAS_LIVE_CORRECTION",
    "SIE_IMPORT_LEGACY_REVIEW_REQUIRED",
    "DB_PERMISSION_DENIED",
    "NOT_FOUND",
    "VALIDATION_ERROR",
    "CONFLICT",
  }
)
"""The database's refusals of an import that the next night meets again. Any other code (a statement timeout, a dropped
connection, a deadlock) is a night that failed."""


class Verdict(NamedTuple):
  stop: bool
  reason: Reason


def fortnox_topup_error_verdict(error: Exception) -> Verdict:
  """Whether a run's error stops the top-up, and the reason the connection shows. A stop is a refusal that will be the same
  tomorrow; everything else is a night that failed, tried again the next night."""
  if isinstance(error, TopupStop):
    return Verdict(True, error.reason)
  # The file or the books refuse the top-up: an append refusal, or a file the import does not take.
  if isinstance(error, SIEJobValidationError):
    return Verdict(True, _error_reason(error.code, error))
  if isinstance(error, SIEJobDatabaseError):
    if error.code in _REFUSING_DATABASE_CODES:
      return Verdict(True, _error_reason(error.code, error))
    # Another import of the company still going, a lock that was not free.
    if error.code in ("SIE_IMPORT_UNFINISHED", "TRANSIENT_ERROR"):
      return Verdict(False, _error_reason(error.code, error))
    return Verdict(False, _OWN_REASONS["unexpected"])
  if isinstance(error, FiscalYearSelectionError):
    years = ", ".join(map(str, error.unknown_years))
    return Verdict(
      True,
      {
        "code": "FORTNOX_TOPUP_SOURCE_YEAR_MISSING",
        "message": f"Räkenskapsår {years} finns inte längre i Fortnox.",
        "message_en": f"Fiscal year {years} no longer exists in Fortnox.",
      },
    )
  # resolve_consent's own answers: no connection, or no token. It answers a read that failed the same way, so they are tried
  # again and stop on the third night.
  if isinstance(error, ConsentResolutionError) and 400 <= error.status < 500:
    return Verdict(False, _registry_reason("PROVIDER_AUTH_EXPIRED" if error.status == 401 else "PROVIDER_CONSENT_NOT_FOUND"))
  # A dead token (also after the one replacement), a closed register, a missing licence: Fortnox refused.
  provider_code = classify_provider_error(error)
  if provider_code and is_provider_refusal(error):
    return Verdict(True, _registry_reason(provider_code))
  if isinstance(error, ExecutionBudgetExceeded):
    return Verdict(False, _OWN_REASONS["unfinished"])
  return Verdict(False, _OWN_REASONS["providerDown" if provider_code else "unexpected"])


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


# ── The file ─────────────────────────────────────────────────────────


type SourceRef = tuple[str, int]
"""A voucher's series and number in Fortnox."""


def _file_for_year(year: SIEAppendYear, files: list[tuple[str, dict[str, Any]]]) -> tuple[str, dict[str, Any]]:
  """The fetched file (its text and what the parser read) that holds a year's vouchers: the one whose #RAR lies within it."""

  def within(stats: Mapping[str, Any]) -> bool:
    start, end = stats["fiscalYearStart"], stats["fiscalYearEnd"]
    return bool(start and end and start >= year.start and end <= year.end)

  found = next((file for file in files if within(file[1]["stats"])), None)
  if found is None:
    raise TopupStop(
      {
        "code": "FORTNOX_TOPUP_SOURCE_YEAR_MISSING",
        "message": f"Fortnox har inget räkenskapsår som motsvarar räkenskapsåret {year.name}.",
        "message_en": f"Fortnox has no fiscal year matching the fiscal year {year.name}.",
      }
    )
  program = found[1]["header"].get("program")
  if program != FORTNOX_SIE_PROGRAM:
    # The plan matches source numbers within one program: under another name every voucher of the year would read as new.
    sv, en = ("inget", "none") if program is None else (program, program)
    raise TopupStop(
      {
        "code": "FORTNOX_TOPUP_PROGRAM_CHANGED",
        "message": f"SIE-filen för {year.name} anger programmet {sv}, inte Fortnox som importen av året. Verifikationerna kan inte jämföras säkert.",
        "message_en": f"The SIE file for {year.name} names the program {en}, not Fortnox as the import of the year did. "
        + "Its vouchers cannot be compared safely.",
      }
    )
  return found


_VER_FIELDS: Final = js_re(r'"(?:[^"\\]|\\.)*"|\S+')
_WHOLE_NUMBER: Final = re.compile(r"[0-9]+")


def _ver_line_ref(line: str) -> SourceRef | None:
  """A #VER line's series and number as fields 1 and 2, quoted or not; None for any other line."""
  fields = _VER_FIELDS.findall(js_trim(line))
  if len(fields) < 3 or fields[0].upper() != "#VER":
    return None
  series, number = (f[1:-1] if len(f) >= 2 and f[0] == f[-1] == '"' else f for f in fields[1:3])
  return (series, int(number)) if _WHOLE_NUMBER.fullmatch(number) else None


def without_source_vouchers(raw: str, parsed: dict[str, Any], drop: Set[SourceRef], year_name: str) -> tuple[str, dict[str, Any], int]:
  """The file without the vouchers `drop` names, as `(raw, parsed, dropped)`: each such #VER line and its block, up to the
  line that closes it. Read back by the parser, which must find exactly the other vouchers, or the file is not used: a
  voucher the books reversed is never booked again because a file was laid out in a way this did not expect."""

  def named(voucher: Mapping[str, Any]) -> bool:
    return not voucher.get("numberOmitted") and (voucher["series"], voucher["number"]) in drop

  dropped = [voucher for voucher in parsed["vouchers"] if named(voucher)]
  if not dropped:
    return raw, parsed, 0
  kept: list[str] = []
  skipping = False
  for line in re.split(r"(?<=\n)", raw):
    if skipping:
      skipping = js_trim(line) != "}"
    elif _ver_line_ref(line) in drop:
      skipping = True
    else:
      kept.append(line)
  content = "".join(kept)
  reread = parse_sie_file(content)
  if len(reread["vouchers"]) != len(parsed["vouchers"]) - len(dropped) or any(map(named, reread["vouchers"])):
    refs = ", ".join(f"{voucher['series']}{voucher['number']}" for voucher in dropped)
    raise TopupStop(
      {
        "code": "FORTNOX_TOPUP_REVERSED_NOT_SKIPPED",
        "message": f"Verifikationerna {refs} i {year_name} hämtades från Fortnox förut och är makulerade här, men kunde inte lämnas utanför "
        + "Fortnox fil. Hämtningen stoppades så att de inte bokförs igen.",
        "message_en": f"Vouchers {refs} in {year_name} were fetched from Fortnox before and are reversed here, but could not be left out of the "
        + "Fortnox file. The fetch was stopped so that they are not booked again.",
      }
    )
  return content, reread, len(dropped)


# ── The books ────────────────────────────────────────────────────────


async def reversed_fortnox_vouchers(session: AsyncSession, company_id: str, year: SIEAppendYear) -> set[SourceRef]:
  """The vouchers a year received from Fortnox and has reversed since, by storno or by undoing their import, that no posted
  entry of a Fortnox import holds. The append matches source numbers among posted entries only (so an undone append can be
  made again by hand), so the night would book each of them again, and again after every storno of it. One a posted entry
  holds again (a re-run migration, an append by hand) is the plan's to decide.

  A completed batch records its program in its documentation, one undone before it completed only in its manifest."""
  found = await session.execute(
    text(
      """WITH entries AS (
        SELECT e.status, COALESCE(e.source_voucher_series, '') AS series, e.source_voucher_number AS number
          FROM journal_entries e JOIN sie_imports b ON b.id = e.import_batch_id
         WHERE e.company_id = CAST(:c AS uuid) AND e.fiscal_period_id = CAST(:p AS uuid)
           AND e.status IN ('reversed', 'posted') AND e.source_voucher_number IS NOT NULL
           AND b.company_id = e.company_id AND b.fiscal_period_id = e.fiscal_period_id
           AND (b.migration_documentation->>'sourceSystem' = :program OR b.manifest->>'source_program' = :program))
      SELECT series, number FROM entries WHERE status = 'reversed' EXCEPT SELECT series, number FROM entries WHERE status = 'posted'"""
    ),
    {"c": company_id, "p": year.fiscal_period_id, "program": FORTNOX_SIE_PROGRAM},
  )
  return {(series, int(number)) for series, number in found}


async def _still_on(session: AsyncSession, company_id: str, setting: Setting) -> bool:
  """Whether the setting is still the choice a run was started under: on, for the same connection, and not changed since.
  Read again right before the run is claimed and before each year is imported, so a member who switches it off while the
  night's run waits or goes on stops what is not booked yet."""
  found = await session.execute(
    text("SELECT value FROM extension_data WHERE company_id = CAST(:c AS uuid) AND extension_id = :e AND key = :k"),
    {"c": company_id, "e": _EXTENSION_ID, "k": FORTNOX_TOPUP_KEY},
  )
  current = parse_setting(found.scalar_one_or_none())
  await session.commit()
  return bool(current and current["enabled"] and all(current[key] == setting[key] for key in ("changedAt", "consentId")))


# ── The night ────────────────────────────────────────────────────────


def _now_ms() -> float:
  return time.time() * 1000


async def _sleep_ms(ms: float) -> None:
  await asyncio.sleep(ms / 1000)


def _iso(ms: float) -> str:
  return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _prior_failures(setting: Setting, previous: Run | None) -> int:
  """The failed nights in a row before this one, under the same choice; `previous` is settled. A run whose import is still
  going carries the count from before it."""
  if previous is None or previous["settingChangedAt"] != setting["changedAt"]:
    return 0
  failures: int = previous["failures"]
  return failures if previous["outcome"] in ("failed", "running") else 0


def _is_due(run: Run | None, now: float) -> bool:
  if run is None:
    return True
  started_at = js_date_parse(run["startedAt"])
  return started_at is not None and now - started_at >= (_CLAIM_STALE_MS if run["finishedAt"] is None else _DUE_AFTER_MS)


async def _fetch_fortnox_years(session: AsyncSession, company_id: str, consent_id: str, years: list[int]) -> list[dict[str, Any]]:
  """The export of every selected Fortnox year. A year Fortnox could not serve is the night's error. Fortnox ends an access
  token a moment before the expiry stamped on it, so a refusal of the token asks once for a new one and tries again, as the
  register import does."""

  async def fetch(access_token: str, provider_company_id: str | None) -> list[dict[str, Any]]:
    fetched = await fetch_provider_sie_files("fortnox", access_token, provider_company_id, years=years)
    failed = fetched["failedYears"]
    # A refused token first: it is the failure a new token can cure.
    failure = next((year for year in failed if year["code"] == "PROVIDER_AUTH_EXPIRED"), failed[0] if failed else None)
    if failure is None:
      return fetched["files"]
    message = f"Fortnox SIE export failed for {failure['year']}: {failure['error']}"
    raise RuntimeError(message) if failure["code"] == "PROVIDER_SIE_FETCH_FAILED" else ProviderCallError(failure["code"], "fortnox", message)

  connection = await resolve_consent(session, company_id, consent_id)
  await session.commit()
  if connection["consent"]["provider"] != "fortnox":
    raise TopupStop(_registry_reason("PROVIDER_CONSENT_NOT_FOUND"))
  try:
    return await fetch(connection["accessToken"], connection.get("providerCompanyId"))
  except Exception as error:
    if classify_provider_error(error) != "PROVIDER_AUTH_EXPIRED":
      raise
    replacement = await resolve_consent(session, company_id, consent_id, rejected_access_token=connection["accessToken"])
    await session.commit()
    if replacement["accessToken"] == connection["accessToken"]:
      raise
  log.info("fortnox top-up token replaced after a refusal", {"companyId": company_id})
  return await fetch(replacement["accessToken"], replacement.get("providerCompanyId"))


@dataclass(frozen=True, slots=True)
class _Candidate:
  company_id: str
  setting: Setting
  run: Run | None
  row_id: str | None
  version: str | None
  """The run row's updated_at as read."""


def _empty_result() -> dict[str, Any]:
  """due: companies whose top-up is on and whose run was due."""
  return dict.fromkeys(("due", "ran", "added", "nothingNew", "failed", "stopped", "running"), 0)


_COUNTED_AS: Final = {"added": "added", "nothing_new": "nothingNew", "failed": "failed", "stopped": "stopped"}


async def run_fortnox_topups(
  session: AsyncSession,
  *,
  deadline: float,
  hard_deadline: float,
  now: Callable[[], float] = _now_ms,
  sleep: Callable[[float], Awaitable[None]] = _sleep_ms,
) -> dict[str, Any]:
  """runFortnoxTopups: every company whose top-up is on and due, the longest waiting first, starting none after `deadline`
  and cutting the one in flight at `hard_deadline` (epoch ms). Answers the FortnoxTopupSweepResult counts; `paused` when the
  installation's SIE imports are paused, which is not the company's failure: nothing ran and nothing was recorded."""
  worker = _Worker(session, hard_deadline=hard_deadline, now=now, sleep=sleep)
  if not accepts_sie_jobs() or not runs_sie_jobs():
    return {**worker.result, "paused": True}
  candidates = await worker.candidates()
  worker.result["due"] = len(candidates)
  for candidate in candidates:
    if now() >= deadline:
      break
    try:
      await worker.run_company(candidate)
    except Exception as error:
      # A claim or a result the database refused: this company waits for the next run, the others still get theirs.
      await session.rollback()
      log.error("fortnox top-up run could not be recorded", error, {"companyId": candidate.company_id})  # noqa: TRY400 (the TS log line)
  return worker.result


@dataclass(slots=True)
class _Worker:
  session: AsyncSession
  hard_deadline: float
  now: Callable[[], float]
  sleep: Callable[[float], Awaitable[None]]
  result: dict[str, Any] = field(default_factory=_empty_result)

  async def candidates(self) -> list[_Candidate]:
    found = await self.session.execute(
      text(
        """SELECT s.company_id::text, s.value AS setting, r.id::text AS row_id, r.value AS run, r.updated_at::text AS version
        FROM extension_data s
        LEFT JOIN extension_data r ON r.company_id = s.company_id AND r.extension_id = s.extension_id AND r.key = :run
        WHERE s.extension_id = :e AND s.key = :setting ORDER BY s.id"""
      ),
      {"e": _EXTENSION_ID, "setting": FORTNOX_TOPUP_KEY, "run": FORTNOX_TOPUP_RUN_KEY},
    )
    rows = found.mappings().all()
    await self.session.commit()
    due: list[_Candidate] = []
    for row in rows:
      setting, run = parse_setting(row["setting"]), parse_run(row["run"])
      view = fortnox_topup_view(setting, run)
      if setting and view and view["enabled"] and _is_due(run, self.now()):
        due.append(_Candidate(row["company_id"], setting, run, row["row_id"], row["version"]))
    return sorted(due, key=lambda candidate: candidate.run["startedAt"] if candidate.run else "")

  async def run_company(self, candidate: _Candidate) -> None:
    # Switched off or changed since the list was read: not tonight.
    if not await _still_on(self.session, candidate.company_id, candidate.setting):
      return
    previous = await settled_run(self.session, candidate.company_id, candidate.run, self.now()) if candidate.run else None
    await self.session.commit()
    if previous and previous["outcome"] == "stopped" and previous["settingChangedAt"] == candidate.setting["changedAt"]:
      # The last night failed after it ended (it was ended from outside, or the import it left going failed), the third in a
      # row: the stop is kept as that night's run, and nothing runs.
      if await self._claim(candidate, previous) is None:
        return
      self.result["ran"] += 1
      run = previous
    else:
      night = _Night(self, candidate, _prior_failures(candidate.setting, previous))
      claimed = await self._claim(candidate, night.claim())
      if claimed is None:
        return
      self.result["ran"] += 1
      run = await night.run()
      await self.session.execute(
        text("UPDATE extension_data SET value = CAST(:v AS jsonb) WHERE id = CAST(:id AS uuid)"), {"id": claimed, "v": js_stringify(run)}
      )
      await self.session.commit()
    self.result[_COUNTED_AS.get(run["outcome"], "running")] += 1
    reason = {"reason": run["reason"]["code"]} if run["reason"] else {}
    log.info("fortnox top-up run finished", {"companyId": candidate.company_id, "outcome": run["outcome"], "added": run["added"], **reason})

  async def _claim(self, candidate: _Candidate, claim: Run) -> str | None:
    """Take a company's run: compare-and-set on the run row's updated_at, which every write moves, so a second delivery of
    the cron that read the same row gets nothing. The first run of a company inserts the row, unless another delivery did."""
    if candidate.row_id is not None:
      claimed = await self.session.execute(
        text(
          """UPDATE extension_data SET value = CAST(:v AS jsonb)
          WHERE id = CAST(:id AS uuid) AND updated_at = CAST(CAST(:version AS text) AS timestamptz) RETURNING id::text"""
        ),
        {"id": candidate.row_id, "version": candidate.version, "v": js_stringify(claim)},
      )
    else:
      claimed = await self.session.execute(
        text(
          """INSERT INTO extension_data (company_id, user_id, extension_id, key, value)
          VALUES (CAST(:c AS uuid), CAST(:u AS uuid), :e, :k, CAST(:v AS jsonb)) ON CONFLICT DO NOTHING RETURNING id::text"""
        ),
        {"c": candidate.company_id, "u": candidate.setting["changedBy"], "e": _EXTENSION_ID, "k": FORTNOX_TOPUP_RUN_KEY, "v": js_stringify(claim)},
      )
    row_id: str | None = claimed.scalar_one_or_none()
    await self.session.commit()
    return row_id


class _Night:
  """One company's night."""

  def __init__(self, worker: _Worker, candidate: _Candidate, failures_before: int) -> None:
    self.session, self.now, self.sleep = worker.session, worker.now, worker.sleep
    self.company_id, self.setting = candidate.company_id, candidate.setting
    self.failures_before = failures_before
    self.started_at = _iso(worker.now())
    self.until = min(worker.hard_deadline, worker.now() + _COMPANY_BUDGET_MS)
    self.added = self.skipped_duplicates = self.skipped_reversed = 0

  def claim(self) -> Run:
    return {**self._end("running", failures=self.failures_before), "finishedAt": None}

  def _end(self, outcome: str, reason: Reason | None = None, *, failures: int = 0) -> Run:
    return {
      "settingChangedAt": self.setting["changedAt"],
      "startedAt": self.started_at,
      "finishedAt": _iso(self.now()),
      "outcome": outcome,
      "added": self.added,
      "skippedDuplicates": self.skipped_duplicates,
      "skippedReversed": self.skipped_reversed,
      "failures": failures,
      "reason": reason,
    }

  def _done(self) -> Run:
    return self._end("added" if self.added > 0 else "nothing_new")

  def _failed(self, reason: Reason) -> Run:
    """Tried again the next night, until the third failed night in a row."""
    failures = self.failures_before + 1
    if failures < FORTNOX_TOPUP_MAX_FAILURES:
      return self._end("failed", reason, failures=failures)
    return self._end("stopped", _repeated(reason), failures=failures)

  async def run(self) -> Run:
    """Never raises: every way out is a run to record."""
    try:
      return await self._top_up()
    except Exception as error:
      await self.session.rollback()
      verdict = fortnox_topup_error_verdict(error)
      # A refusal or Fortnox's own state is the company's, recorded on the connection; only an error nobody expected is ours
      # to look at.
      if verdict.reason["code"] == _OWN_REASONS["unexpected"]["code"]:
        log.error("fortnox top-up failed", error, {"companyId": self.company_id})  # noqa: TRY400 (the TS log line)
      return self._end("stopped", verdict.reason) if verdict.stop else self._failed(verdict.reason)

  async def _top_up(self) -> Run:
    session, company_id = self.session, self.company_id
    member = await read_live_membership(session, self.setting["changedBy"], company_id)
    if member is None or not is_bookkeeping_writer_role(member.role):
      raise TopupStop(_OWN_REASONS["actor"])
    years = await appendable_sie_years(session, company_id, FORTNOX_SIE_PROGRAM)
    await session.commit()
    if not years:
      raise TopupStop(_registry_reason("PROVIDER_TOPUP_NO_OPEN_YEAR"))
    # The Fortnox year a year's import came from, as the fetcher selects years: by the year its first day is in.
    selection = sorted({int((year.source_year["start"] if year.source_year else year.start)[:4]) for year in years})
    # The provider calls get the run's time less the imports' share, as a deadline on the clock the execution budget keeps.
    fetched = await with_execution_deadline(
      _now_ms() + (self.until - self.now()) - _IMPORT_RESERVE_MS,
      "fortnox-topup",
      lambda: _fetch_fortnox_years(session, company_id, self.setting["consentId"], selection),
    )
    files = [(file["rawContent"], parse_sie_file(file["rawContent"])) for file in fetched]
    stored = await load_mappings(session, company_id)
    for year in years:
      ended = await self._year(year, files, stored)
      if ended is not None:
        return ended
    return self._done()

  async def _year(self, year: SIEAppendYear, files: list[tuple[str, dict[str, Any]]], stored: list[dict[str, Any]]) -> Run | None:
    """One year's new vouchers through the append; the run when it ends here, None to go on with the next year."""
    session, company_id, member = self.session, self.company_id, self.setting["changedBy"]
    raw, parsed = _file_for_year(year, files)
    raw, parsed, dropped = without_source_vouchers(raw, parsed, await reversed_fortnox_vouchers(session, company_id, year), year.name)
    self.skipped_reversed += dropped
    # Switched off or changed since the run began: nothing more is booked.
    if not await _still_on(session, company_id, self.setting):
      return self._done()
    options = {
      "filename": f"fortnox-{today_iso_stockholm(datetime.fromtimestamp(self.now() / 1000, UTC))}.se",
      "createFiscalPeriod": False,
      "importOpeningBalances": False,
      "importTransactions": True,
      "onExistingPeriod": "append",
    }
    door = {"source": "migration", "via": "provider_migration", "fetchedBy": {"type": "cron", "user_id": member, "label": "fortnox-topup"}}
    mappings = suggest_sie_mappings(parsed, BAS_REFERENCE, stored)["mappings"]
    try:
      job = await sie_service.submit_sie_job(session, UUID(company_id), UUID(member), raw, mappings, options, None, "provider_migration", door)
      await session.commit()
    except SIEJobValidationError as error:
      if error.code != "SIE_IMPORT_APPEND_NOTHING_NEW":
        raise
      # Every voucher of the year is booked already: nothing to add tonight.
      await session.rollback()
      self.skipped_duplicates += (error.details or {}).get("possible_duplicates") or 0
      return None
    import_id = str(job["id"])
    settled = await self._settle_import(import_id)
    # Left to the SIE worker: the connection reads what it comes to, and an import that fails then counts on top of the nights
    # before.
    if settled is None or is_sie_job_unresolved(settled["job_state"]):
      return {**self._end("running", failures=self.failures_before), "importId": import_id}
    if settled["job_state"] == "failed":
      log.warn("fortnox top-up import failed", {"companyId": company_id, "importId": import_id, "reason": settled.get("error_message")})
      return self._failed(_OWN_REASONS["importFailed"])
    counts = append_counts(settled)
    self.added += counts["added"]
    self.skipped_duplicates += counts["skippedDuplicates"]
    return None

  async def _settle_import(self, import_id: str) -> dict[str, Any] | None:
    """Run an import the top-up started, here or by waiting for the worker that holds it, until it ends or the run's time
    does."""
    about = {"companyId": self.company_id, "importId": import_id}
    try:
      await sie_service.run_sie_worker(import_id, budget_ms=max(0, self.until - self.now()))
    except Exception as error:
      # The SIE worker cron carries the job on; the reads below see where it got.
      log.warn("fortnox top-up import not run here", {**about, "reason": str(error)})
    job: dict[str, Any] | None = None
    while True:
      try:
        job = await get_sie_job(self.session, {"company_id": self.company_id, "id": import_id})
        await self.session.commit()
        if job is not None and not is_sie_job_unresolved(job["job_state"]):
          return job
      except Exception as error:
        # A read that failed says nothing about the import: read again, and past the run's time the connection reads it from
        # the job.
        await self.session.rollback()
        log.warn("fortnox top-up import state unreadable", {**about, "reason": str(error)})
      if self.now() + _JOB_POLL_MS >= self.until:
        return job
      await self.sleep(_JOB_POLL_MS)
