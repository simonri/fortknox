"""The AGI filing state of a salary run (port of src/lib/salary/agi-submission-state.ts).

It combines the run row's authoritative timestamps (agi_generated_at, agi_submitted_at) with the Skatteverket
integration's per-period submission record (extension_data `agi_submission_{period}`, or the receipt on
agi_declarations once the kvittens reconciliation removed that cache; see `source`). The record is optional: without
the integration, or for a period never submitted, the state falls back to what the run row alone says.

The record is keyed by PERIOD, but a period can hold more than one run: correcting a booked run marks the original
'corrected' and inserts a correction run for the same month. A correction is a full replacement declaration with its
OWN kvittens, so every function here first resolves the record against the run before trusting it.

Records keep the TS's AgiSubmissionState keys (status, signeringslank, kvittensnummer, signeradAv, signeradTid,
submittedAt, submittedAtEstimated, source, inlamningId, tillstand, meddelande, salaryRunId, updatedAt).
"""

from collections.abc import Mapping
from typing import Any, Literal

from api.common.pdf.number_text import js_date_parse_ms
from api.tax.agi_filed import AGI_RECEIPT_STATUSES

type AgiSubmissionState = Mapping[str, Any]
type AgiFilingState = Literal["none", "generated", "underlag_submitted", "awaiting_signing", "signed"]
# The run fields the derivation reads (id, agi_generated_at, agi_submitted_at); `id` enables the exact match.
type AgiFilingRun = Mapping[str, Any]


def _epoch(value: Any) -> int | None:
  """Date.parse to epoch ms; None for a missing or unparseable timestamp."""
  if not value or not isinstance(value, str):
    return None
  return js_date_parse_ms(value)


def agi_filed_for_run(run: Mapping[str, Any], declaration: Mapping[str, Any] | None) -> bool:
  """Whether the run's declaration is already filed: the one rule for every writer, so a filed declaration is never
  rewritten. The run's own kvittens stamp (agi_submitted_at) is authoritative. Without it, a receipt on the row
  (`status`, `submitted_at`) counts only when it is not older than the run's XML: a correction run that took over the
  original's filed row before the generator reset its filing state kept that original's status and kvittens, and its
  own declaration is still unfiled."""
  if run.get("agi_submitted_at"):
    return True
  if not declaration or declaration["status"] not in AGI_RECEIPT_STATUSES:
    return False
  receipt_at = _epoch(declaration.get("submitted_at"))
  generated_at = _epoch(run.get("agi_generated_at"))
  return receipt_at is None or generated_at is None or receipt_at >= generated_at


def resolve_run_agi_submission(run: AgiFilingRun, submission: AgiSubmissionState | None) -> AgiSubmissionState | None:
  """The period record when it provably belongs to `run`, else None (the caller falls back to the run row). Three
  signals, strongest first:

  1. `salaryRunId` on the record, an exact match: the integration writes it when it posts the underlag.
  2. For a signed record on a filed run, `signeradTid` (or `submittedAt`) against `run.agi_submitted_at`: the run's
     kvittens stamp comes from the same moment, so a receipt signed at another moment is another declaration's.
  3. `updatedAt` against `run.agi_generated_at`: a record older than the run's XML describes what the XML replaced,
     and a run with no XML owns nothing.
  """
  if not submission or not submission.get("status"):
    return None

  salary_run_id = submission.get("salaryRunId")
  if salary_run_id:
    return submission if run.get("id") and salary_run_id == run.get("id") else None

  generated_at = _epoch(run.get("agi_generated_at"))
  submitted_at = _epoch(run.get("agi_submitted_at"))
  record_updated_at = _epoch(submission.get("updatedAt"))

  if submission.get("status") == "signed" and submitted_at is not None:
    signerad_tid = submission.get("signeradTid")
    signed_at = _epoch(signerad_tid if signerad_tid is not None else submission.get("submittedAt"))
    return submission if signed_at is None or signed_at == submitted_at else None

  # A filed run is terminal: an in-flight underlag for the period belongs to a later run.
  if submitted_at is not None:
    return None

  if generated_at is None:
    return None
  if record_updated_at is not None and record_updated_at < generated_at:
    return None
  return submission


def derive_agi_filing_state(run: AgiFilingRun, submission: AgiSubmissionState | None) -> AgiFilingState:
  """Only the record that belongs to this run advances its state; agi_submitted_at (stamped when a kvittens is seen)
  is authoritative over the cached record. A rejected underlag renders as plain 'generated'."""
  own = resolve_run_agi_submission(run, submission)
  status = own.get("status") if own else None
  if run.get("agi_submitted_at") or status == "signed":
    return "signed"
  if status == "awaiting_signing":
    return "awaiting_signing"
  if status == "underlag_submitted":
    return "underlag_submitted"
  if run.get("agi_generated_at"):
    return "generated"
  return "none"


def resolve_run_agi_kvittensnummer(run: AgiFilingRun, submission: AgiSubmissionState | None) -> str | None:
  """The kvittensnummer the run may show as its own receipt: None unless the record is signed and provably the run's,
  so no two runs of a month ever show the same kvittens."""
  own = resolve_run_agi_submission(run, submission)
  if not own or own.get("status") != "signed":
    return None
  return own.get("kvittensnummer")
