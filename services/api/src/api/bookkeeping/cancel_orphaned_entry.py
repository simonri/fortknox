"""Compensation for a posted voucher a failed multi-step workflow orphaned (port of
lib/bookkeeping/cancel-orphaned-entry.ts).

Every function here is best-effort and never raises: each caller is already on a decided error path (a CAS-conflict
response that is correct for the client and must not be replaced by a 500), so a failure is logged at error level
with what an operator needs to finish the cleanup by hand.

Transaction boundaries: the TS made each Supabase call its own transaction. Here the engine's storno runs in the
caller's transaction WITHOUT a savepoint around it, because the engine allocates the reversal's voucher number in that
transaction (allocate_voucher_number) and reports it on the error only when no row used it; rolling a savepoint back
would also un-allocate the number, and the gap documented next would then not exist. The gap insert runs in its own
savepoint, so a refused insert leaves the caller's transaction usable. A storno tried again after the busy bank-account lock runs in that same transaction: the
engine rolls each refused write back to its own savepoint, so the attempt leaves the transaction usable.
"""

# ruff: noqa: TRY400 - log.error is the TS log.error, logged without a traceback

from collections.abc import Callable
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import cash_account_busy, engine, posting_port
from api.bookkeeping.ledger_business_events import voucher_storno_business_event
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.rows import pg_error_message
from api.bookkeeping.service import EntryAlreadyReversedError, get_unused_voucher_allocation
from api.common.dates import today_iso_stockholm
from api.common.port_stub import PortStub

log = structlog.get_logger("cancel-orphaned-entry")

_INSERT_GAP = text("""
  INSERT INTO voucher_gap_explanations (company_id, user_id, fiscal_period_id, voucher_series, gap_start, gap_end, explanation)
  VALUES (CAST(:company_id AS uuid), CAST(:user_id AS uuid), CAST(:fiscal_period_id AS uuid), :voucher_series, :gap_start, :gap_end,
          :explanation)
""")

_ORPHAN_STILL_STANDS = text("""
  SELECT EXISTS (
      SELECT 1 FROM journal_entries
      WHERE company_id = CAST(:company_id AS uuid) AND id = CAST(:id AS uuid) AND status = 'posted'
    ) AND NOT EXISTS (
      SELECT 1 FROM journal_entries
      WHERE company_id = CAST(:company_id AS uuid) AND reverses_id = CAST(:id AS uuid) AND status = 'posted'
    )
""")


def _pg_code(error: DBAPIError) -> str | None:
  orig = getattr(error, "orig", None)
  code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
  return code if isinstance(code, str) else None


async def record_voucher_gap_explanation(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  user_id: UUID | str,
  fiscal_period_id: str,
  voucher_series: str,
  voucher_number: int,
  explanation: str,
) -> bool:
  """Document a single voucher number as an explained break in the verifikationsnummerserie (BFNAR 2013:2: the
  series must be unbroken, and any break needs a documented reason; an undocumented one blocks year-end closing in
  the readiness check).

  A stranded voucher occupies exactly one number, so the gap is the closed range [voucher_number, voucher_number].
  Every reader keys explanations on `voucher_series:gap_start:gap_end` (the voucher-gaps view, the
  `gnubok_list_voucher_gaps` MCP tool, the year-end readiness check), so a single-number gap MUST be written with
  gap_start == gap_end or it is invisible to all of them. The columns are exactly the table's NOT NULL ones.

  Returns True when the gap is documented (or already was), False otherwise (logged, never raised).
  """
  payload: dict[str, Any] = {
    "company_id": str(company_id),
    "user_id": str(user_id),
    "fiscal_period_id": fiscal_period_id,
    "voucher_series": voucher_series,
    "gap_start": voucher_number,
    "gap_end": voucher_number,
    "explanation": explanation,
  }
  try:
    async with session.begin_nested():
      await session.execute(_INSERT_GAP, payload)
  except DBAPIError as e:
    # 23505 = the exact gap is already documented (unique on company_id, fiscal_period_id, voucher_series,
    # gap_start, gap_end). A retry hitting an existing row is the desired end state, and the stored explanation
    # (possibly a human's) wins.
    if _pg_code(e) == "23505":
      return True
    log.error("failed to record voucher gap explanation (gap stays undocumented)", error=pg_error_message(e), **payload)
    return False
  except PortStub:
    raise
  except Exception as e:
    log.error("unexpected failure recording voucher gap explanation (gap stays undocumented)", error=repr(e), **payload)
    return False
  return True


async def reverse_orphaned_journal_entry(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  journal_entry_id: str,
  gap_explanation: str,
  storno_event: Callable[[], dict[str, Any]] | None = None,
) -> None:
  """Storno a posted journal entry that could not be linked to its transaction.

  The bookkeeping engine posts entries before the transaction CAS runs. When that CAS definitively fails, the entry
  is immutable and must be reversed, never edited or cancelled in place. Compensation is best-effort so the caller
  can preserve the original conflict response.

  `storno_event` is the door's own ledger.storno event for the posting port; without one the event is ledger.storno of
  the verifikat reversed, system_derived: nobody chose this storno, the compensation did. Under strict a failed event
  write stops the storno like any other failure here.

  A storno refused by the busy bank-account lock (cash_account_busy: its lines insert, or the compare-and-set that
  marks the original reversed, which the engine reports as EntryAlreadyReversedError after cancelling its own reversal)
  changed nothing, so it is tried again while the original still stands: posted, with no posted storno pointing at it.
  Given up on the first refusal, the verifikat stayed posted beside a bank row that still read as unbooked, and the
  row was then booked a second time.
  """

  def default_event() -> dict[str, Any]:
    return voucher_storno_business_event(entry_id=journal_entry_id, occurred_on=today_iso_stockholm(), link_basis=link_basis_columns("system_derived"))

  retry_delays = cash_account_busy.CASH_ACCOUNT_BUSY_RETRY.delays_ms
  for attempt in range(len(retry_delays) + 1):
    try:
      await posting_port.reverse_journal_entry(session, company_id, user_id, entry_id=journal_entry_id, event=storno_event or default_event)
      return
    except PortStub:
      # A missing port is not a failed storno to log and step over (DECISIONS, bookkeeping.api.01 fix round 3).
      raise
    except Exception as e:
      reverse_error = e

    unused_voucher = get_unused_voucher_allocation(reverse_error)
    # The original posted voucher is live accounting evidence, never a gap. Only the engine can identify an exact
    # reversal number that its durable sequence allocated before a reversal row existed.
    if unused_voucher is not None:
      await record_voucher_gap_explanation(
        session,
        company_id=company_id,
        user_id=user_id,
        fiscal_period_id=unused_voucher.fiscalPeriodId,
        voucher_series=unused_voucher.voucherSeries,
        voucher_number=unused_voucher.voucherNumber,
        explanation=gap_explanation,
      )

    busy_refusal = cash_account_busy.is_cash_account_busy(reverse_error) or isinstance(reverse_error, EntryAlreadyReversedError)
    if busy_refusal and attempt < len(retry_delays) and await _orphan_still_stands(session, company_id, journal_entry_id):
      log.warning(
        "storno of orphaned journal entry refused by a busy bank-account lock; retrying",
        companyId=str(company_id),
        journalEntryId=journal_entry_id,
        attempt=attempt + 1,
      )
      await cash_account_busy.wait_before_busy_retry(retry_delays[attempt])
      continue

    log.error(
      "failed to storno orphaned journal entry",
      error=repr(reverse_error),
      companyId=str(company_id),
      journalEntryId=journal_entry_id,
      unusedVoucher=unused_voucher,
    )
    return


async def _orphan_still_stands(session: AsyncSession, company_id: UUID | str, journal_entry_id: str) -> bool:
  """The orphan still needs its storno: posted, and no posted storno points at it. Anything else (reversed meanwhile, a
  storno that landed but whose cleanup failed, an unreadable state) stops the retries: a second storno of an entry
  already netted would reverse it twice. Never raises."""
  try:
    async with session.begin_nested():
      return (await session.execute(_ORPHAN_STILL_STANDS, {"company_id": str(company_id), "id": journal_entry_id})).scalar_one()
  except Exception as e:
    log.warning(
      "could not read whether the orphaned journal entry still stands; not retrying its storno",
      error=repr(e),
      companyId=str(company_id),
      journalEntryId=journal_entry_id,
    )
    return False


async def cancel_orphaned_payment_entry(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, journal_entry_id: str, explanation: str) -> bool:
  """Compensation for the payment-flow CAS guard: a payment voucher was posted, but the invoice row was settled by a
  concurrent request between our read and write, so the voucher belongs to no payment. Cancel it and document the
  voucher-number gap (BFNAR 2013:2 requires gaps to be explained).

  The cancel and the gap explanation run in one database transaction through the engine's gated cleanup door
  (cancel_orphaned_entry): a posted voucher can only be cancelled there, and only as the fresh orphan of the acting
  user's own workflow. The voucher keeps its lines. Best-effort by design: failures are logged loudly, not raised.

  Returns True when the voucher is cancelled, False when it stays posted: a caller that reports what stands (a partial
  commit) names it then.
  """
  try:
    error = await engine.cancel_orphaned_entry(session, company_id, user_id, journal_entry_id, gap_explanation=explanation)
    if error:
      # The voucher stays posted and visible; this line carries what an operator needs to storno it and document
      # the gap by hand.
      log.error(
        "failed to cancel orphaned payment voucher (manual cleanup needed)",
        error=error,
        companyId=str(company_id),
        journalEntryId=journal_entry_id,
        explanation=explanation,
      )
      return False
    return True
  except PortStub:
    raise
  except Exception as e:
    # Hard never-throw guarantee: the caller is about to return the correct CAS-conflict response, and an unexpected
    # failure here must not replace it with a 500.
    log.error("unexpected failure while cancelling orphaned payment voucher", error=repr(e), companyId=str(company_id), journalEntryId=journal_entry_id)
    return False
