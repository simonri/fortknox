"""Administrative undo of an executed year-end closing (bokslut): the port of scripts/undo-year-end-closing.ts and its
gate, scripts/lib/year-end-undo-gate.ts. The command line is `uv run python -m api.cli bookkeeping
undo-year-end-closing` (api.cli.bookkeeping).

Restores a company to the state just before "Verkställ bokslut" so the dispositions/preview step can be re-run,
WITHOUT violating verifikat immutability: every journal change is a storno posted through the bookkeeping engine
(BFL 5 kap 5 §), reached through the posting port as the owner's in-app reopen (lib/core/bookkeeping/
fiscal-year-reopen.ts) reaches it: while POSTING_EVENTS is shadow or strict each storno records the same ledger.storno
event, the year reopened as its subject, the owner's request (user_created) as its basis. Nothing is edited or deleted.

What it does, in order:
  1. Preconditions: the period has a closing entry; the årsredovisning has no legal weight yet (no submission, no
     signed signature, no signed/filed version; see `evaluate_year_end_undo_gate`). A version still
     ready_for_signature is superseded before anything else so its pending signature requests cannot be signed; the
     next period (if any) is open and has no closing entry of its own. Other posted entries in the next period are
     reported but do not block (their balances are independent of the IB; the re-run's continuity check revalidates
     everything).
  2. Reverse the next period's result_appropriation entry (2099 -> 2098).
  3. Reverse the next period's opening_balance entry. reverse_entry() itself clears opening_balance_entry_id +
     opening_balances_set on the period (two-step, per enforce_opening_balance_immutability).
  4. Reset the next period's continuity_verified to NULL.
  5. Reopen the closed period (is_closed=false, closed_at=null, locked_at=null).
  6. Reverse the closing entry (storno in the reopened period).
  7. Clear closing_entry_id. This must come AFTER the storno: the enforce_opening_balance_immutability trigger only
     allows detaching a closing entry that is reversed with a posted storno chain.
  8. Write an explicit audit_log row (BFNAR 2013:2 kap. 8: reopening is a sensitive control change) and verify the
     final state.

RESUMABLE: every step is idempotent-or-skipped, so if a run dies midway (e.g. after the reopen but before the detach)
simply re-run with the same arguments: already-reversed entries are skipped, the reopen is skipped when the period is
already open, and the run continues from the first incomplete step. Each mutating step is made durable on its own
(`checkpoint`, a COMMIT from the command line) as each Supabase call of the TS committed on its own.

Dispositions already booked in the period (periodiseringsfond, SLP, överavskrivningar) are NOT touched: only the
closing entry and the two auto-generated new-year entries are reversed.
"""

import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import posting_port
from api.bookkeeping.engine import Entry, is_uuid
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.rows import pg_error_message
from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.db import DBContext, set_session_context

ACTOR_LABEL = "cli:undo-year-end-closing"

# ── The årsredovisning gate (scripts/lib/year-end-undo-gate.ts) ─────────────────────────────────────────────────────
#
# Reopening a closed year is only lawful while the annual report built on it has no legal weight yet. What gives it
# weight, read from the schema:
#
#   - a signature: arsredovisning_signature_requests.status = 'signed' (the signed_atomic CHECK ties signed_at to
#     that status; both are checked so a hand-edited row cannot slip through);
#   - a signed or filed version: annual_report_versions.status in ('signed', 'filed', 'registered');
#   - any arsredovisning_submissions row. Submissions are never deleted or cancelled (they close via status), so any
#     row at all means the report has entered the filing pipeline and a human must look first.
#
# Adoption at the årsstämma (fastställelse) is not recorded as a distinct fact: arsredovisning_narratives.agm_date is
# the draft content of the fastställelseintyg, typed in before anyone signs. It is surfaced as a warning so the
# operator confirms with the customer, but does not block on its own.
#
# What does NOT block: pending or declined signature requests and draft or superseded versions. A version still
# 'ready_for_signature' is returned in versions_to_supersede: the caller supersedes it so its pending slots can no
# longer be signed against numbers the reopen is about to change.


class GateSubmission(TypedDict):
  id: str
  status: str


class GateSignatureRequest(TypedDict):
  id: str
  status: str
  signed_at: str | None
  annual_report_version_id: str | None


class GateVersion(TypedDict):
  id: str
  version_number: int
  status: str


@dataclass(frozen=True, slots=True)
class YearEndUndoGateInput:
  submissions: list[GateSubmission]
  signature_requests: list[GateSignatureRequest]
  versions: list[GateVersion]
  # arsredovisning_narratives.agm_date for the period, if any.
  agm_date: str | None
  # Today as YYYY-MM-DD (Swedish local date).
  today: str


@dataclass(frozen=True, slots=True)
class YearEndUndoGateResult:
  # Non-empty means refuse the reopen.
  blockers: list[str]
  warnings: list[str]
  # ready_for_signature versions the reopen must supersede.
  versions_to_supersede: list[GateVersion]
  # Pending requests bound to a version in versions_to_supersede.
  voided_requests: list[GateSignatureRequest]


LEGALLY_BINDING_VERSION_STATUSES = frozenset({"signed", "filed", "registered"})


def evaluate_year_end_undo_gate(input_: YearEndUndoGateInput) -> YearEndUndoGateResult:
  blockers: list[str] = []
  warnings: list[str] = []

  if input_.submissions:
    statuses = ", ".join(dict.fromkeys(s["status"] for s in input_.submissions))
    blockers.append(f"an årsredovisning submission exists for this period (status: {statuses}): refuse to reopen")

  signed = [r for r in input_.signature_requests if r["status"] == "signed" or r["signed_at"] is not None]
  if signed:
    blockers.append(f"{len(signed)} årsredovisning signature(s) already signed for this period: refuse to reopen")

  for v in input_.versions:
    if v["status"] in LEGALLY_BINDING_VERSION_STATUSES:
      blockers.append(f"årsredovisning version {v['version_number']} is {v['status']}: refuse to reopen")

  versions_to_supersede = [v for v in input_.versions if v["status"] == "ready_for_signature"]
  superseded_ids = {v["id"] for v in versions_to_supersede}

  pending = [r for r in input_.signature_requests if r["status"] == "pending" and r["signed_at"] is None]
  voided_requests = [r for r in pending if r["annual_report_version_id"] is not None and r["annual_report_version_id"] in superseded_ids]
  unbound = [r for r in pending if r["annual_report_version_id"] is None]
  declined = [r for r in input_.signature_requests if r["status"] == "declined"]

  if voided_requests:
    warnings.append(
      f"{len(voided_requests)} pending signature request(s) are bound to a version that will be "
      + "superseded; they can no longer be signed and the next finalize prepares fresh slots"
    )
  if unbound:
    warnings.append(f"{len(unbound)} unbound pending signer slot(s) kept as the roster for the next finalize")
  if declined:
    warnings.append(f"{len(declined)} declined signature request(s) kept as evidence")
  if input_.agm_date and input_.agm_date <= input_.today:
    warnings.append(
      f"an årsstämma date ({input_.agm_date}) is recorded for this period: confirm with the customer "
      + "that no stämma adopted the årsredovisning before reopening"
    )

  return YearEndUndoGateResult(blockers, warnings, versions_to_supersede, voided_requests)


# ── The undo (scripts/undo-year-end-closing.ts main) ───────────────────────────────────────────────────────────────


class UndoBlockedError(Exception):
  """The TS's fail(): printed as `BLOCKED: <message>`, exit 1."""


class UndoVerificationError(Exception):
  """The final state check failed: printed as `VERIFICATION FAILED: inspect state manually`, exit 1."""

  def __init__(self, details: dict[str, Any]) -> None:
    super().__init__("VERIFICATION FAILED: inspect state manually")
    self.details = details


@dataclass(slots=True)
class UndoOutput:
  """Where the run reports: console.log, console.warn. The command line prints them to stdout and stderr."""

  log: Callable[[str], None]
  warn: Callable[[str], None]


@dataclass(slots=True)
class UndoResult:
  committed: bool
  superseded_version_ids: list[str] = field(default_factory=list)
  storno_ids: list[str] = field(default_factory=list)


type Checkpoint = Callable[[], Awaitable[None]]

_ENTRY_COLUMNS = "id::text AS id, voucher_series, voucher_number, entry_date::text AS entry_date, description, source_type, status"
# A fiscal_periods row as PostgREST returned it: dates as YYYY-MM-DD, timestamps as JSON (ISO 8601) strings.
_PERIOD_COLUMNS = """
  id::text AS id, name, period_start::text AS period_start, period_end::text AS period_end, is_closed,
  to_jsonb(closed_at) #>> '{}' AS closed_at, to_jsonb(locked_at) #>> '{}' AS locked_at,
  closing_entry_id::text AS closing_entry_id, opening_balance_entry_id::text AS opening_balance_entry_id
"""


def reopen_storno_business_event(*, period_id: str, occurred_on: str, link_basis: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """The event of one storno the reopen makes (kind ledger.storno, linked with role reversal), dated the day it is made:
  the subject is the year reopened, as for the stornos the year-end close makes of its own verifikat. One event per
  storno, each verifikat posted on its own. Built only while POSTING_EVENTS is on."""
  basis = link_basis or {}
  link_evidence = basis.get("link_evidence")
  return {
    "kind": "ledger.storno",
    "category": None,
    "occurredOn": occurred_on,
    "subject": {"type": "fiscal_period", "id": period_id},
    "evidence": {"link_basis": basis.get("link_basis"), "link_evidence": link_evidence},
    "pendingOperationId": (link_evidence or {}).get("pending_operation_id"),
    "mappingVersion": None,
    "jurisdiction": "SE",
  }


async def reverse_through_port(
  session: AsyncSession, company_id: str, user_id: str, entry_id: str, *, period_id: str, link_basis: Callable[[], Mapping[str, Any] | None]
) -> Entry:
  """reverseThroughPort: the storno of one verifikat through the posting port: reverseEntry gets the call it always
  got, and while POSTING_EVENTS is on the storno's event (the period as subject, today in Stockholm, the door's basis) is
  linked before its number."""
  return await posting_port.reverse_journal_entry(
    session,
    company_id,
    user_id,
    entry_id=entry_id,
    event=lambda: reopen_storno_business_event(period_id=period_id, occurred_on=today_iso_stockholm(), link_basis=link_basis()),
  )


def label(e: dict[str, Any]) -> str:
  number = "null" if e["voucher_number"] is None else str(e["voucher_number"])
  return f'{e["voucher_series"] or "A"}{number} {e["entry_date"]} "{e["description"]}" [{e["source_type"]}/{e["status"]}]'


def _fail(message: str) -> UndoBlockedError:
  return UndoBlockedError(message)


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  async with session.begin_nested():
    return [dict(r) for r in (await session.execute(text(sql), params)).mappings().all()]


async def _maybe_one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """`.maybeSingle()` whose error the TS ignored: no row on an error too."""
  try:
    rows = await _rows(session, sql, params)
  except DBAPIError:
    return None
  return rows[0] if len(rows) == 1 else None


async def undo_year_end_closing(
  session: AsyncSession,
  *,
  company_id: str,
  period_id: str,
  user_id: str | None,
  commit: bool,
  checkpoint: Checkpoint,
  out: UndoOutput,
) -> UndoResult:
  """Run the undo (or, with commit=False, the read-only dry run that prints the planned actions). Raises
  UndoBlockedError on a refused precondition or a failed step, UndoVerificationError when the final state is wrong;
  anything else (an engine error from a storno) propagates as the TS's `FAILED:`."""
  params = {"c": company_id, "p": period_id}
  if not is_uuid(company_id) or not is_uuid(period_id):
    raise _fail("fiscal period not found: invalid input syntax for type uuid")
  # The service role's run: no signed-in user (auth.uid() was null), a system actor for the audit triggers. The
  # stornos and the explicit audit_log row carry the attribution user themselves.
  await set_session_context(session, DBContext(company_id=UUID(company_id), actor_type="system", actor_label=ACTOR_LABEL))

  # ── Load period ────────────────────────────────────────────────
  period = await _maybe_one(session, f"SELECT {_PERIOD_COLUMNS} FROM fiscal_periods WHERE id = CAST(:p AS uuid) AND company_id = CAST(:c AS uuid)", params)
  if period is None:
    raise _fail("fiscal period not found: JSON object requested, multiple (or no) rows returned")

  out.log(f"Period: {period['name']} ({period['period_start']} - {period['period_end']})")
  if not period["closing_entry_id"]:
    raise _fail("period has no closing_entry_id: nothing to undo")
  if not period["is_closed"]:
    out.warn("  note: period is not closed (resuming a partial undo, or year-end failed midway)")

  # ── Preconditions ──────────────────────────────────────────────
  # Årsredovisning gate: only legal acts block (a signature, a signed or filed version, a Bolagsverket submission).
  try:
    submissions = await _rows(
      session,
      "SELECT id::text AS id, status FROM arsredovisning_submissions WHERE company_id = CAST(:c AS uuid) AND fiscal_period_id = CAST(:p AS uuid)",
      params,
    )
    signature_requests = await _rows(
      session,
      """
        SELECT id::text AS id, status, to_jsonb(signed_at) #>> '{}' AS signed_at, annual_report_version_id::text AS annual_report_version_id
          FROM arsredovisning_signature_requests WHERE company_id = CAST(:c AS uuid) AND fiscal_period_id = CAST(:p AS uuid)
      """,
      params,
    )
    versions = await _rows(
      session,
      "SELECT id::text AS id, version_number, status FROM annual_report_versions WHERE company_id = CAST(:c AS uuid) AND fiscal_period_id = CAST(:p AS uuid)",
      params,
    )
    narratives = await _rows(
      session,
      "SELECT agm_date::text AS agm_date FROM arsredovisning_narratives WHERE company_id = CAST(:c AS uuid) AND fiscal_period_id = CAST(:p AS uuid)",
      params,
    )
  except DBAPIError as e:
    raise _fail(f"failed to read årsredovisning state: {pg_error_message(e)}") from e
  if len(narratives) > 1:
    raise _fail("failed to read årsredovisning state: JSON object requested, multiple (or no) rows returned")

  gate = evaluate_year_end_undo_gate(
    YearEndUndoGateInput(
      submissions=submissions,  # type: ignore[arg-type]
      signature_requests=signature_requests,  # type: ignore[arg-type]
      versions=versions,  # type: ignore[arg-type]
      agm_date=narratives[0]["agm_date"] if narratives else None,
      today=today_iso_stockholm(),
    )
  )
  if gate.blockers:
    raise _fail("\n  ".join(gate.blockers))
  for w in gate.warnings:
    out.warn(f"  note: {w}")

  settings = await _maybe_one(
    session, "SELECT bookkeeping_locked_through::text AS bookkeeping_locked_through FROM company_settings WHERE company_id = CAST(:c AS uuid)", params
  )
  locked_through = settings["bookkeeping_locked_through"] if settings else None
  if locked_through and locked_through >= period["period_end"]:
    raise _fail(f"company lock date {locked_through} covers the period end: clear it first")

  closing_entry = await _maybe_one(
    session,
    f"SELECT {_ENTRY_COLUMNS} FROM journal_entries WHERE id = CAST(:e AS uuid) AND company_id = CAST(:c AS uuid)",
    {**params, "e": period["closing_entry_id"]},
  )
  if closing_entry is None:
    raise _fail("closing entry row not found")
  if closing_entry["status"] not in ("posted", "reversed"):
    raise _fail(f"closing entry has unexpected status ({closing_entry['status']})")
  out.log(f"Closing entry: {label(closing_entry)}")

  # ── Next period + its auto-generated entries ───────────────────
  # Chain lookup first, then date-based fallback (day after period_end), mirroring findNextPeriod() in
  # period-service: periods created before the previous_period_id chain was wired up must still be found.
  next_sql = f"SELECT {_PERIOD_COLUMNS} FROM fiscal_periods WHERE company_id = CAST(:c AS uuid)"
  next_period = await _maybe_one(session, next_sql + " AND previous_period_id = CAST(:p AS uuid)", params)
  if next_period is None:
    next_period = await _maybe_one(session, next_sql + " AND period_start = CAST(:d AS date)", {**params, "d": add_days_iso(period["period_end"], 1)})

  ib_entry: dict[str, Any] | None = None
  appropriation_entry: dict[str, Any] | None = None

  if next_period is not None:
    out.log(f"Next period: {next_period['name']} ({next_period['period_start']} - {next_period['period_end']})")
    if next_period["is_closed"] or next_period["closing_entry_id"]:
      raise _fail("next period is itself closed: undo that year first")
    if next_period["locked_at"]:
      raise _fail("next period is locked: unlock it first")

    try:
      next_entries = await _rows(
        session,
        f"""
          SELECT {_ENTRY_COLUMNS} FROM journal_entries
           WHERE company_id = CAST(:c AS uuid) AND fiscal_period_id = CAST(:n AS uuid) AND status <> 'cancelled'
           ORDER BY voucher_number ASC
        """,
        {**params, "n": next_period["id"]},
      )
    except DBAPIError:
      next_entries = []

    for e in next_entries:
      if e["status"] != "posted":
        continue
      # The IB entry is matched by the period's own link when set; the source_type scan is the fallback for a partial
      # run where the link was already cleared but a posted IB somehow remains.
      if e["source_type"] == "opening_balance" and (not next_period["opening_balance_entry_id"] or e["id"] == next_period["opening_balance_entry_id"]):
        ib_entry = e
      elif e["source_type"] == "result_appropriation":
        appropriation_entry = e
      else:
        # Real bookkeeping already exists in the new year. That is fine for the reset itself (their balances are
        # independent of the IB), but say so loudly so the operator has thought about it.
        out.warn(f"  note: next period has other posted entries, e.g. {label(e)}")
    if ib_entry:
      out.log(f"Opening balance entry: {label(ib_entry)}")
    if appropriation_entry:
      out.log(f"Result appropriation entry: {label(appropriation_entry)}")
  else:
    out.log("No next period found: only the closing entry will be reversed")

  # ── Attribution ────────────────────────────────────────────────
  if not user_id:
    owner = await _maybe_one(
      session, "SELECT user_id::text AS user_id, role FROM company_members WHERE company_id = CAST(:c AS uuid) AND role = 'owner' LIMIT 1", params
    )
    if owner is not None:
      user_id = owner["user_id"]
    else:
      any_member = await _maybe_one(session, "SELECT user_id::text AS user_id FROM company_members WHERE company_id = CAST(:c AS uuid) LIMIT 1", params)
      if any_member is None:
        raise _fail("no company member to attribute the stornos to")
      user_id = any_member["user_id"]
      out.warn("WARNING: no owner found; attributing to an arbitrary member. Pass --user-id.")
  out.log(f"Attribution user: {user_id}")
  assert user_id is not None

  if not commit:
    out.log("\nDry run only. Planned actions:")
    for v in gate.versions_to_supersede:
      out.log(
        f"  0. Supersede årsredovisning version {v['version_number']} (ready_for_signature); "
        + f"{len(gate.voided_requests)} pending signature request(s) can no longer be signed"
      )
    if appropriation_entry:
      out.log(f"  1. Storno {label(appropriation_entry)}")
    if ib_entry:
      out.log(f"  2. Storno {label(ib_entry)} (clears IB link + flag on next period)")
    if next_period is not None:
      out.log("  3. Reset next period continuity_verified to NULL")
    if period["is_closed"] or period["locked_at"]:
      out.log(f"  4. Reopen {period['name']}: is_closed=false, closed_at=null, locked_at=null")
    if closing_entry["status"] == "posted":
      out.log(f"  5. Storno {label(closing_entry)}")
    out.log("  6. Clear closing_entry_id on the reopened period (+ audit_log)")
    out.log("Re-run with --commit to apply.")
    return UndoResult(committed=False)

  result = UndoResult(committed=True)

  # ── Execute ────────────────────────────────────────────────────
  # Void the stale annual report first, so nobody can sign it while the year is being reopened. Same transition the
  # product makes when a report is re-finalized (ready_for_signature -> superseded); the version and its pending
  # requests stay as history, nothing is deleted. Requests are NOT marked 'declined': that status records a board
  # member refusing to sign (ABL 8 kap. evidence), which is not what happened.
  superseded: list[dict[str, Any]] = []
  for v in gate.versions_to_supersede:
    try:
      updated = await _rows(
        session,
        """
          UPDATE annual_report_versions SET status = 'superseded'
           WHERE id = CAST(:v AS uuid) AND company_id = CAST(:c AS uuid) AND fiscal_period_id = CAST(:p AS uuid) AND status = 'ready_for_signature'
          RETURNING id::text AS id, version_number
        """,
        {**params, "v": v["id"]},
      )
    except DBAPIError as e:
      raise _fail(f"failed to supersede årsredovisning version {v['version_number']}: {pg_error_message(e)}") from e
    if not updated:
      raise _fail(f"årsredovisning version {v['version_number']} changed status during the undo: re-run to re-evaluate")
    await checkpoint()
    superseded.append(updated[0])
  if superseded:
    # Close the check-then-act window: a signature recorded between the gate read and the supersede would make the
    # reopen unlawful.
    try:
      recheck = await _rows(
        session,
        """
          SELECT id::text AS id, status, signed_at FROM arsredovisning_signature_requests
           WHERE company_id = CAST(:c AS uuid) AND fiscal_period_id = CAST(:p AS uuid)
        """,
        params,
      )
    except DBAPIError as e:
      raise _fail(f"failed to re-read signature requests: {pg_error_message(e)}") from e
    if any(r["status"] == "signed" or r["signed_at"] is not None for r in recheck):
      raise _fail("a signature was recorded while the undo ran: stop and review before reopening")
    out.log(
      f"Superseded årsredovisning version(s) {', '.join(str(v['version_number']) for v in superseded)}; "
      + f"{len(gate.voided_requests)} pending signature request(s) voided"
    )
  result.superseded_version_ids = [v["id"] for v in superseded]

  async def storno(entry: dict[str, Any]) -> dict[str, Any]:
    reversal = await reverse_through_port(session, company_id, user_id, entry["id"], period_id=period_id, link_basis=lambda: link_basis_columns("user_created"))
    await checkpoint()
    result.storno_ids.append(str(reversal["id"]))
    return dict(reversal)

  if appropriation_entry:
    out.log("Reversing result appropriation entry…")
    s = await storno(appropriation_entry)
    out.log(f"  posted storno {s['voucher_series']}{s['voucher_number']}")

  if ib_entry:
    out.log("Reversing opening balance entry…")
    s = await storno(ib_entry)
    out.log(f"  posted storno {s['voucher_series']}{s['voucher_number']}")

  if next_period is not None:
    try:
      await _execute(
        session,
        "UPDATE fiscal_periods SET continuity_verified = NULL WHERE id = CAST(:n AS uuid) AND company_id = CAST(:c AS uuid)",
        {**params, "n": next_period["id"]},
      )
    except DBAPIError as e:
      raise _fail(f"failed to reset continuity_verified: {pg_error_message(e)}") from e
    await checkpoint()

  if period["is_closed"] or period["locked_at"]:
    out.log("Reopening the closed period…")
    # closing_entry_id is NOT cleared here: the immutability trigger only allows detaching a closing entry that is
    # already storno-reversed, so the link is cleared after the storno below.
    try:
      await _execute(
        session,
        "UPDATE fiscal_periods SET is_closed = false, closed_at = NULL, locked_at = NULL WHERE id = CAST(:p AS uuid) AND company_id = CAST(:c AS uuid)",
        params,
      )
    except DBAPIError as e:
      raise _fail(f"failed to reopen period: {pg_error_message(e)}") from e
    await checkpoint()
  else:
    out.log("Period already open (resume): skipping reopen")

  closing_storno_label = "already reversed (resume)"
  if closing_entry["status"] == "posted":
    out.log("Reversing closing entry…")
    s = await storno(closing_entry)
    closing_storno_label = f"{s['voucher_series']}{s['voucher_number']}"
    out.log(f"  posted storno {closing_storno_label}")
  else:
    out.log("Closing entry already reversed (resume): skipping storno")

  out.log("Detaching closing entry from the period…")
  try:
    await _execute(session, "UPDATE fiscal_periods SET closing_entry_id = NULL WHERE id = CAST(:p AS uuid) AND company_id = CAST(:c AS uuid)", params)
  except DBAPIError as e:
    raise _fail(f"failed to clear closing_entry_id: {pg_error_message(e)}") from e
  await checkpoint()

  # Audit trail AFTER the mutations so the row describes what actually happened (BFNAR 2013:2 kap. 8
  # behandlingshistorik). The automatic write_audit_log trigger also recorded each UPDATE individually.
  versions_text = ", ".join(str(v["version_number"]) for v in superseded)
  description = (
    f"Administrative year-end undo: period reopened ({period['name']}, {period['period_start']} to {period['period_end']}); "
    + f"closing entry {closing_entry['voucher_series'] or 'A'}{closing_entry['voucher_number']} reversed by storno {closing_storno_label} "
    + "and detached; auto-generated new-year entries reversed on user request."
    + (
      f" Årsredovisning version(s) {versions_text} superseded; {len(gate.voided_requests)} pending signature request(s) voided (unsigned, no legal weight)."
      if superseded
      else ""
    )
  )
  old_state = {
    "is_closed": period["is_closed"],
    "closed_at": period["closed_at"],
    "locked_at": period["locked_at"],
    "closing_entry_id": period["closing_entry_id"],
  }
  new_state = {
    "is_closed": False,
    "closed_at": None,
    "locked_at": None,
    "closing_entry_id": None,
    "superseded_annual_report_version_ids": [v["id"] for v in superseded],
    "voided_signature_request_ids": [r["id"] for r in gate.voided_requests],
  }
  # BFNAR 2013:2 kap. 8: the behandlingshistorik row is part of the undo. The mutations above are already committed,
  # so retry the insert before giving up.
  audit_error: str | None = None
  for attempt in range(1, 4):
    try:
      await _execute(
        session,
        """
          INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, description, old_state, new_state)
          VALUES (CAST(:u AS uuid), CAST(:c AS uuid), 'UPDATE', 'fiscal_periods', CAST(:p AS uuid), :description,
                  CAST(:old AS jsonb), CAST(:new AS jsonb))
        """,
        {**params, "u": user_id, "description": description, "old": json.dumps(old_state), "new": json.dumps(new_state)},
      )
      await checkpoint()
      audit_error = None
      break
    except DBAPIError as e:
      audit_error = pg_error_message(e)
      out.warn(f"  audit_log insert attempt {attempt}/3 failed: {audit_error}")
  if audit_error is not None:
    raise _fail(
      f"audit_log insert failed after 3 attempts: {audit_error}\n"
      + "The period state itself is valid (all mutations completed), but the undo is NOT "
      + "complete until the behandlingshistorik row exists (BFNAR 2013:2 kap. 8). "
      + "Insert the audit_log row manually (see auditRow in this script for the exact "
      + "content) before treating the undo as done."
    )

  # ── Verify ─────────────────────────────────────────────────────
  closing_after = await _maybe_one(
    session, "SELECT status FROM journal_entries WHERE id = CAST(:e AS uuid) AND company_id = CAST(:c AS uuid)", {**params, "e": closing_entry["id"]}
  )
  period_after = await _maybe_one(
    session,
    "SELECT is_closed, locked_at, closing_entry_id::text AS closing_entry_id FROM fiscal_periods WHERE id = CAST(:p AS uuid) AND company_id = CAST(:c AS uuid)",
    params,
  )
  next_after = (
    await _maybe_one(
      session,
      """
        SELECT opening_balance_entry_id::text AS opening_balance_entry_id, opening_balances_set, continuity_verified
          FROM fiscal_periods WHERE id = CAST(:n AS uuid) AND company_id = CAST(:c AS uuid)
      """,
      {**params, "n": next_period["id"]},
    )
    if next_period is not None
    else None
  )

  ok = (
    closing_after is not None
    and closing_after["status"] == "reversed"
    and period_after is not None
    and period_after["is_closed"] is False
    and period_after["locked_at"] is None
    and period_after["closing_entry_id"] is None
    and (next_period is None or (next_after is not None and next_after["opening_balance_entry_id"] is None and next_after["opening_balances_set"] is False))
  )
  if not ok:
    raise UndoVerificationError({"closingAfter": closing_after, "periodAfter": period_after, "nextAfter": next_after})

  out.log("\nDone. The period is open again; the dispositions/preview step can be re-run.")
  return result


async def _execute(session: AsyncSession, sql: str, params: dict[str, Any]) -> None:
  async with session.begin_nested():
    await session.execute(text(sql), params)


def target_label(*, user: str, host: str, port: int, database: str) -> str:
  """The database a run mutates, as the operator restates it with --confirm-url (no password)."""
  return f"postgresql://{user}@{host}:{port}/{database}"


__all__ = [
  "GateSignatureRequest",
  "GateSubmission",
  "GateVersion",
  "UndoBlockedError",
  "UndoOutput",
  "UndoResult",
  "UndoVerificationError",
  "YearEndUndoGateInput",
  "YearEndUndoGateResult",
  "evaluate_year_end_undo_gate",
  "label",
  "target_label",
  "undo_year_end_closing",
]
