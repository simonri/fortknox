"""Booking-time duplicate guard with the bound `force` override (port of src/lib/transactions/booking-duplicate-guard.ts,
at the f55bc8614 pin since banking.delta.11), as one function for the categorize doors.

About to mint a NEW verifikat for a bank line: if the ledger already books this affärshändelse, a second verifikat would
double-count one real event (BFL 5 kap 1-2 §). The guard refuses with TRANSACTION_BOOK_POSSIBLE_DUPLICATE and the
candidate; the caller confirms with force=true bound to the reviewed candidate, which is re-detected here, and a bypass
leaves a durable behandlingshistorik record (BFNAR 2013:2 p. 9.16). The skattekonto half needs the kontering, so the
categorize door runs it once the mapping is known: run_skattekonto_tax_guard, same code, same override.

Fail-open without force (a detection error never blocks a legitimate booking), fail-closed with it.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import Logger
from api.transactions import booking_duplicate, skattekonto_tax_double
from api.transactions.booking_duplicate import BookedDuplicateCandidate, dismissal_payload, record_duplicate_dismissal


def _mismatch(override: Mapping[str, Any], candidate: BookedDuplicateCandidate | None) -> dict[str, Any]:
  return {
    "ok": False,
    "code": "TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH",
    "details": {
      "expected_duplicate_transaction_id": override.get("expected_duplicate_transaction_id"),
      "expected_duplicate_journal_entry_id": override.get("expected_duplicate_journal_entry_id"),
      "detected_transaction_id": candidate["transaction_id"] if candidate else None,
      "detected_journal_entry_id": candidate["journal_entry_id"] if candidate else None,
    },
  }


async def _append_dismissal_record(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  target: Mapping[str, Any],
  candidate: BookedDuplicateCandidate,
  via: str | None,
  log: Logger,
) -> None:
  """Best-effort: never blocks the booking."""
  try:
    await record_duplicate_dismissal(session, company_id, user_id, str(target["id"]), dismissal_payload(str(target["id"]), candidate, via))
  except Exception as err:
    log.error("failed to append duplicate-dismissal behandlingshistorik", error=str(err))  # noqa: TRY400 - logged as the TS log.error did


async def run_booking_duplicate_guard(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  target: Mapping[str, Any],
  override: Mapping[str, Any],
  log: Logger,
  *,
  exclude: Mapping[str, Any] | None = None,
  record_dismissal: bool = True,
  via: str | None = None,
  defer_force_to_skattekonto: bool = False,
) -> dict[str, Any]:
  """`{ok: True, verdict}` (how the guard let the booking through: `{kind: clear | forced | detection_failed}`, for the
  decision's checks), or `{ok: False, code: TRANSACTION_BOOK_POSSIBLE_DUPLICATE, details: {candidate}}`, or `{ok: False,
  code: TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH, details}`.

  A force must name the re-detected candidate (its journal_entry_id or transaction_id); an honoured force records the
  dismissal, unless `record_dismissal` is False (the dry runs). With `defer_force_to_skattekonto`, a force naming a
  verifikat these halves do not detect but which can be a skattekonto candidate answers `deferredForce`, and
  run_skattekonto_tax_guard must re-detect exactly it.

  A target that carries its `counter_lines` (the booking dialog, whose lines are typed) is judged on both halves at once,
  detect_kontering_booking_duplicate."""
  force = bool(override.get("force"))
  try:
    if target.get("counter_lines"):
      candidate = await skattekonto_tax_double.detect_kontering_booking_duplicate(session, company_id, target, exclude)
    else:
      candidate = await booking_duplicate.detect_booking_duplicate(session, company_id, target, exclude)
    if not force:
      if candidate:
        return {"ok": False, "code": "TRANSACTION_BOOK_POSSIBLE_DUPLICATE", "details": {"candidate": candidate}}
      return {"ok": True, "verdict": {"kind": "clear"}}
    expected_tx = override.get("expected_duplicate_transaction_id")
    expected_je = override.get("expected_duplicate_journal_entry_id")
    if (
      not candidate
      and defer_force_to_skattekonto
      and expected_je
      and await skattekonto_tax_double.is_skattekonto_tax_candidate_for(session, company_id, str(target["date"]), expected_je)
    ):
      return {"ok": True, "verdict": {"kind": "clear"}, "deferredForce": expected_je}
    if not candidate or not (
      (candidate["journal_entry_id"] and candidate["journal_entry_id"] == expected_je)
      or (candidate["transaction_id"] and candidate["transaction_id"] == expected_tx)
    ):
      return _mismatch(override, candidate)
    log.warning(
      "booking-time duplicate guard bypassed",
      reason="force=true",
      transactionId=target["id"],
      dismissedTransactionId=candidate["transaction_id"],
      dismissedJournalEntryId=candidate["journal_entry_id"],
    )
    if record_dismissal:
      await _append_dismissal_record(session, company_id, user_id, target, candidate, via, log)
    return {"ok": True, "verdict": {"kind": "forced", "journal_entry_id": candidate["journal_entry_id"], "transaction_id": candidate["transaction_id"]}}
  except Exception as err:
    if force:
      return {"ok": False, "code": "TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH", "details": {"detection_failed": True}}
    log.warning("booking-time duplicate detection failed (continuing)", error=str(err))
    return {"ok": True, "verdict": {"kind": "detection_failed"}}


async def run_skattekonto_tax_guard(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  target: Mapping[str, Any],
  override: Mapping[str, Any],
  log: Logger,
  *,
  exclude: Mapping[str, Any] | None = None,
  record_dismissal: bool = True,
  via: str | None = None,
  deferred_force: str | None = None,
) -> dict[str, Any]:
  """The skattekonto half for a door whose kontering is known only after run_booking_duplicate_guard ran: without an
  override a candidate is refused with the shared duplicate code; `deferred_force` must be exactly the verifikat
  re-detected here; `allow_duplicate` books, with the dismissal record on a live call. `verdict` is None when the half
  found nothing and nothing was bypassed. A caller whose force was bound to a bank-line candidate does not call this."""
  candidate = await skattekonto_tax_double.detect_skattekonto_tax_double(session, company_id, target, exclude)
  if deferred_force:
    if not candidate or candidate["journal_entry_id"] != deferred_force:
      return _mismatch({"expected_duplicate_journal_entry_id": deferred_force}, candidate)
    log.warning("booking-time duplicate guard bypassed", reason="force=true", transactionId=target["id"], dismissedJournalEntryId=candidate["journal_entry_id"])
    if record_dismissal:
      await _append_dismissal_record(session, company_id, user_id, target, candidate, via, log)
    return {"ok": True, "verdict": {"kind": "forced", "journal_entry_id": candidate["journal_entry_id"], "transaction_id": None}}
  if not candidate:
    return {"ok": True, "verdict": None}
  if override.get("allow_duplicate") is True:
    if not record_dismissal:
      return {"ok": True, "verdict": None}
    await _append_dismissal_record(session, company_id, user_id, target, candidate, "allow_duplicate", log)
    return {"ok": True, "verdict": {"kind": "allowed", "journal_entry_id": candidate["journal_entry_id"], "transaction_id": None}}
  return {"ok": False, "code": "TRANSACTION_BOOK_POSSIBLE_DUPLICATE", "details": {"candidate": candidate}}
