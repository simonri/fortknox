"""The booking-time voucher warnings a door asks before it posts typed lines (port of
src/lib/bookkeeping/voucher-warnings-guard.ts, bookkeeping.api.16, ported early by bookkeeping.delta.03).

A warning is advice the person confirms: the door answers 409 VOUCHER_NEEDS_CONFIRMATION with the warnings until the
request names every code in `acknowledged_warnings`; then it posts and records what was confirmed in the
behandlingshistorik. The checks are the verifikat's own plausibility, duplicates in the books and the blocks' warnings
(api.common.composition.voucher_block_warnings); a check that fails is logged and the posting continues.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.audit import processing_history
from api.audit.processing_history import AppendEventInput
from api.bookkeeping import voucher_duplicate_check, voucher_plausibility
from api.common.composition import voucher_block_warnings


class VoucherWarningsGuardInput(TypedDict):
  entry_date: str
  description: str
  lines: Sequence[Mapping[str, Any]]
  replaces: NotRequired[Mapping[str, Any] | None]
  """The verifikat a rättelse replaces (its date and lines as posted), so a block judges the pair the rättelse posts
  and not the new lines alone."""
  opening_balance: NotRequired[bool]
  """The verifikat being corrected is an ingående balans."""


class GuardOk(TypedDict):
  ok: Literal[True]
  acknowledged: list[dict[str, Any]]


class GuardRefusal(TypedDict):
  ok: Literal[False]
  code: Literal["VOUCHER_NEEDS_CONFIRMATION"]
  details: dict[str, Any]


async def run_voucher_warnings_guard(
  session: AsyncSession,
  company_id: UUID | str,
  input: VoucherWarningsGuardInput,  # noqa: A002 (the TS name)
  log: Any,
  *,
  acknowledged: Sequence[str] | None = None,
  check_duplicates: bool = True,
  exclude_journal_entry_id: str | None = None,
  extra: Sequence[dict[str, Any]] = (),
) -> GuardOk | GuardRefusal:
  """runVoucherWarningsGuard. `check_duplicates=False`: a door that books a bank row (its own bank duplicate guard
  judges that row) or a rättelse (it mirrors its original on purpose). `extra`: warnings the door judged itself,
  confirmed like every other."""
  warnings = list(voucher_plausibility.check_voucher_plausibility(input["lines"]))
  if check_duplicates:
    try:
      # A failed read must not abort the transaction the booking continues in.
      async with session.begin_nested():
        duplicates = await voucher_duplicate_check.detect_voucher_duplicates(session, company_id, input, exclude_journal_entry_id=exclude_journal_entry_id)
      warnings.extend(duplicates)
    except Exception as err:
      log.warning("voucher duplicate detection failed (continuing)", error=str(err))
  replaces = input.get("replaces")
  for block in voucher_block_warnings.VOUCHER_BLOCK_WARNINGS:
    try:
      # A rättelse sent without its own date posts on its original's.
      block_input: dict[str, Any] = {
        "entry_date": input["entry_date"] or (replaces or {}).get("entry_date") or "",
        "lines": input["lines"],
        "replaces": replaces if replaces is not None else None,
      }
      if input.get("opening_balance"):
        block_input["opening_balance"] = True
      async with session.begin_nested():
        warning = await block.warn(session, company_id, block_input)
      if warning:
        warnings.append(warning)
    except Exception as err:
      log.warning(f"voucher block warning {block.id} failed (continuing)", error=str(err))
  warnings.extend(extra)
  if not warnings:
    return {"ok": True, "acknowledged": []}

  confirmed = set(acknowledged or [])
  if any(w["code"] not in confirmed for w in warnings):
    return {"ok": False, "code": "VOUCHER_NEEDS_CONFIRMATION", "details": {"warnings": warnings}}
  return {"ok": True, "acknowledged": warnings}


async def record_voucher_warnings_acknowledged(
  session: AsyncSession, *, company_id: UUID | str, user_id: UUID | str, journal_entry_id: str, warnings: Sequence[Mapping[str, Any]], door: str, log: Any
) -> None:
  """The behandlingshistorik record of a verifikat booked past acknowledged warnings: the codes and the ids they
  pointed at, never the texts (the payload is PII-checked). Best-effort: never fails the booking."""
  if not warnings:
    return
  try:
    await processing_history.append_processing_history_with_session(
      session,
      AppendEventInput(
        company_id=company_id,
        correlation_id=journal_entry_id,
        aggregate_type="Verifikation",
        aggregate_id=journal_entry_id,
        event_type="VoucherWarningsAcknowledged",
        payload={
          "journal_entry_id": journal_entry_id,
          "door": door,
          "codes": [w["code"] for w in warnings],
          "duplicate_of_journal_entry_ids": [
            w["details"]["journal_entry_id"] for w in warnings if isinstance((w.get("details") or {}).get("journal_entry_id"), str)
          ],
          "duplicate_of_transaction_ids": [w["details"]["transaction_id"] for w in warnings if isinstance((w.get("details") or {}).get("transaction_id"), str)],
        },
        actor={"type": "user", "id": str(user_id)},
        occurred_at=datetime.now(UTC),
      ),
    )
  except Exception as err:
    log.exception("failed to append voucher-warnings behandlingshistorik", error=str(err))
