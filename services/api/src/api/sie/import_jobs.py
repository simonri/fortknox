"""The SIE import job's refusals and its resume and undo requests (part of src/lib/import/sie-jobs.ts; submission and its
validation are import_export.api.11's, stubbed in api.sie.service)."""

from collections.abc import Iterable
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.bookkeeping.actor_context import CommitActor, get_actor
from api.bookkeeping.journal_rpc import RpcError
from api.common.user_facing import user_facing
from api.sie import service
from api.sie.account_mapper import is_valid_bas_range
from api.sie.legacy_recovery import SIELegacyReviewRequiredError
from api.sie.live_corrections import find_live_corrections, live_correction_sentence


class SIEJobValidationError(Exception):
  """A finished Swedish sentence naming the file, setting or choice to change. Under the generic code it is marked
  user-facing; a code with its own registry entry keeps that entry's bilingual text."""

  def __init__(self, message: str, code: str = "VALIDATION_ERROR", details: dict[str, Any] | None = None) -> None:
    super().__init__(message)
    self.code = code
    self.details = details
    if code == "VALIDATION_ERROR":
      user_facing(self, code)


class SIEIntakePathError(SIEJobValidationError):
  """A path that is not `<company>/sie-intake/<id>.se` for the active company: another company's file, a traversal
  attempt or a made-up key. Never read."""


class SIEIntakeNotFoundError(SIEJobValidationError):
  """A well-formed intake path with no readable file behind it."""


class SIEJobDatabaseError(Exception):
  """A SIE job RPC the database ran and refused, so nothing started. `code` is the application code every door answers
  with; the SQLSTATE stays on `pg_code` for the logs."""

  def __init__(self, message: str, code: str | None, pg_code: str | None) -> None:
    super().__init__(message)
    self.code = code
    self.pg_code = pg_code


class SIEImportNotFoundError(Exception):
  code = "NOT_FOUND"


def assert_sie_reporting_accounts(accounts: Iterable[str]) -> None:
  """assertSIEReportingAccounts: the financial reports classify by BAS classes 1-8, so no amount may land outside them."""
  unsupported = [account for account in dict.fromkeys(accounts) if not is_valid_bas_range(account)]
  if unsupported:
    raise SIEJobValidationError(
      f"Målkonton {', '.join(unsupported[:5])} stöds inte i balans- och resultatrapporterna. "
      + "Mappa konton med belopp till konton 1000-8999 innan importen startas. Oanvända kontodefinitioner kan behållas.",
      "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS",
      {"account_numbers": unsupported},
    )


# 55000 alone does not say which guard refused; a sentence with its own registry entry keeps that meaning.
_JOB_REFUSALS: Final = {
  "Existing SIE import requires reviewed replacement or reconciliation": "SIE_IMPORT_PERIOD_ALREADY_IMPORTED",
  "Legacy SIE import requires reviewed reconciliation before replacement": "SIE_IMPORT_LEGACY_REVIEW_REQUIRED",
  "SIE undo requires review: an imported voucher has a live correction": "SIE_IMPORT_HAS_LIVE_CORRECTION",
  "SIE undo requires review: an append batch is live": "SIE_IMPORT_HAS_LIVE_APPEND",
  "SIE append requires a completed base import of the year": "SIE_IMPORT_APPEND_NO_BASE",
  "SIE import is unfinished: resume or undo it": "SIE_IMPORT_UNFINISHED",
  "SIE import is unfinished: resume or undo it first": "SIE_IMPORT_UNFINISHED",
}

# The database writes a Swedish sentence for the reader after these codes and a colon.
_PREFIXED_REFUSALS: Final = ("SIE_IMPORT_PERIOD_LOCKED", "SIE_IMPORT_PERIOD_HAS_OPENING_BALANCE")

_CHANGED_RETRY_RAISE: Final = "SIE retry has different mapping or options"
_CHANGED_RETRY_SENTENCE: Final = (
  "Den här filen har redan en import för räkenskapsåret, med en annan kontomappning eller andra "
  + "inställningar än de du valde nu. Ska filen läsas in med de nya valen: öppna importhistoriken och ångra den tidigare importen först."
)

# 55P03 (lock not available) frees itself, which is what TRANSIENT_ERROR says. It is never an existing import.
_CODES: Final = {
  "P0002": "NOT_FOUND",
  "42501": "DB_PERMISSION_DENIED",
  "22P02": "VALIDATION_ERROR",
  "22023": "VALIDATION_ERROR",
  "23505": "CONFLICT",
  "55000": "CONFLICT",
  "55P03": "TRANSIENT_ERROR",
}


def job_database_error(message: str, pg_code: str | None) -> SIEJobDatabaseError:
  prefixed = next((code for code in _PREFIXED_REFUSALS if message.startswith(f"{code}: ")), None) if pg_code == "55000" else None
  if prefixed is not None:
    return user_facing(SIEJobDatabaseError(message[len(prefixed) + 2 :], prefixed, pg_code), prefixed)
  # The same file is already in this year with another mapping or other options: undoing that import is the way on.
  if pg_code == "23505" and message == _CHANGED_RETRY_RAISE:
    code = "SIE_IMPORT_PERIOD_ALREADY_IMPORTED"
    return user_facing(SIEJobDatabaseError(_CHANGED_RETRY_SENTENCE, code, pg_code), code)
  refusal = _JOB_REFUSALS.get(message) if pg_code == "55000" else None
  return SIEJobDatabaseError(message, refusal or _CODES.get(pg_code or "") or pg_code, pg_code)


async def name_live_corrections(
  error: SIEJobDatabaseError, session: AsyncSession, company_id: UUID | str, import_id: UUID | str | None, action: Literal["undo", "replace"]
) -> SIEJobDatabaseError:
  """The live-correction refusal worded for the reader. A lookup that fails or finds nothing never masks the refusal:
  the registry's static sentence then answers."""
  if error.code != "SIE_IMPORT_HAS_LIVE_CORRECTION" or not import_id:
    return error
  try:
    async with session.begin_nested():
      corrections = await find_live_corrections(session, company_id, import_id)
  except SQLAlchemyError:
    return error
  if not corrections:
    return error
  return user_facing(SIEJobDatabaseError(live_correction_sentence(corrections, action), error.code, error.pg_code), error.code)


type SIEImportSource = Literal["sie_file", "provider_migration"]

_SOURCE_LABELS: Final[dict[SIEImportSource, str]] = {"sie_file": "SIE import", "provider_migration": "Provider migration (SIE import)"}


def sie_import_commit_actor(actor: CommitActor | None, source: SIEImportSource = "sie_file") -> dict[str, str] | None:
  """sieImportCommitActor: the `{type, label}` an import's verifikat record as their committer: who submitted the job, which
  the worker that writes them later is not. Sealed into the job manifest as commit_actor; None outside an actor scope."""
  if actor is None:
    return None
  base = _SOURCE_LABELS[source]
  return {"type": actor.type, "label": f"{base}: {actor.label}" if actor.label else base}


def sie_undo_commit_actor(actor: CommitActor | None) -> tuple[str | None, str | None]:
  """The (type, label) the stornos of an undo record as their committer: who asked for it, labelled as an undo."""
  if actor is None:
    return None, None
  return actor.type, f"SIE undo: {actor.label}" if actor.label else "SIE undo"


async def request_sie_job_action(session: AsyncSession, company_id: UUID, user_id: UUID, import_id: str, action: Literal["resume", "undo"]) -> dict[str, Any]:
  """Resume or undo an import; the sie_imports row. A legacy import exists but no job RPC can act on it, so it is refused
  before any is called. A resume keeps the actor the undo request recorded."""
  lookup = await attempt(
    session, "SELECT id, job_state FROM sie_imports WHERE company_id = :c AND id = CAST(CAST(:i AS text) AS uuid)", {"c": company_id, "i": import_id}
  )
  if lookup.error is not None:
    raise lookup.error
  if lookup.first is None:
    raise SIEImportNotFoundError("SIE import not found")
  if not lookup.first["job_state"]:
    raise SIELegacyReviewRequiredError
  try:
    if action == "undo":
      return await service.request_sie_import_undo(session, company_id, import_id, user_id, *sie_undo_commit_actor(get_actor()))
    return await service.resume_sie_import_job(session, company_id, import_id, user_id)
  except RpcError as error:
    # Without a cause: the envelope would read the RPC's own SQLSTATE from it instead of the application code.
    raise await name_live_corrections(job_database_error(error.message, error.code), session, company_id, import_id, "undo") from None
