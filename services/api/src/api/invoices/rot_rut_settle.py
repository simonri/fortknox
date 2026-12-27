"""Settle a ROT/RUT begäran: book Skatteverkets utbetalning and, optionally, link the bank transaction that carried it
(port of src/lib/invoices/rot-rut-settle.ts, ported early by invoicing.api.02).

  Debit  19xx bank account  [amount]
  Credit 1513 Skattereduktion rot/rut      [amount]

Shared by POST /rot-rut/payout-requests/{id}/settle (headless: amount, date and bank account from the caller) and
the bank-row match (the row is linked to the settlement voucher in the same call). Skatteverket pays everything it
decided that day in ONE transfer: settle_rot_rut_payout_request_set books that bundle as one voucher (one 1513 leg
per begäran). A fully paid begäran also clears the öre its invoices carried on 1513 beyond the whole-kronor request
(3740, rot_rut_receivable), recomputed at booking. Under kontantmetoden an invoice whose customer payment booked only the
customer's share has its deduction share booked here, as försäljning and utgående moms for what Skatteverket paid on it,
instead of a 1513 credit (rot_rut_payout_recognition).

The journal entry IS the accounting record: engine failure blocks the whole operation. Everything after the voucher
is best-effort-with-loud-logging, never an unbook (the voucher is immutable per BFL). Amounts are the TS's doubles.
"""

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import rot_rut_entries
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.rot_rut_business_events import RotRutPostingContext
from api.bookkeeping.rows import pg_error_message, pg_row
from api.invoices.clear_settled import clear_settled_invoice_suggestions
from api.invoices.match_log import log_match_event
from api.invoices.payment_date import future_payment_date_refusal
from api.invoices.rot_rut_payout_recognition import get_payout_recognition
from api.invoices.rot_rut_receivable import NO_ROUNDING, get_payout_ore_rounding
from api.money import from_double, round_ore_double, to_double

log = structlog.get_logger("invoices/rot-rut-settle")

SETTLED_REQUEST_COLUMNS = "id, name, deduction_type, status, requested_total, decided_total, decided_at, settlement_journal_entry_id"


def _num(value: Any) -> float:
  return to_double(value)


def _is_settleable(request: Mapping[str, Any]) -> bool:
  """Mirrors the settle guard: no settlement voucher yet and not cancelled/rejected."""
  return not request.get("settlement_journal_entry_id") and request.get("status") not in ("cancelled", "rejected")


def _expected(request: Mapping[str, Any]) -> Any:
  """`decided_total ?? requested_total`."""
  return request["decided_total"] if request.get("decided_total") is not None else request["requested_total"]


async def _attach_settlement_voucher(
  session: AsyncSession, company_id: Any, request: Mapping[str, Any], journal_entry_id: str, amount: float, fully_paid: bool
) -> tuple[dict[str, Any] | None, DBAPIError | None]:
  """CAS on settlement_journal_entry_id IS NULL: two concurrent settles must not both attach and credit 1513 twice.
  (the updated row, None) when it landed, (None, None) when the lock was lost, (None, error) on a refused write."""
  update: dict[str, Any] = {
    "settlement_journal_entry_id": journal_entry_id,
    "status": "paid" if fully_paid else "partially_paid",
    "decided_total": from_double(to_double(request["decided_total"] if request.get("decided_total") is not None else amount)),
  }
  if not request.get("decided_at"):
    update["decided_at"] = datetime.now(UTC)
  assignments = ", ".join(f"{k} = :{k}" for k in update)
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text(f"""
              UPDATE rot_rut_payout_requests SET {assignments}
               WHERE company_id = CAST(:_c AS uuid) AND id = CAST(:_id AS uuid) AND settlement_journal_entry_id IS NULL
              RETURNING {SETTLED_REQUEST_COLUMNS}
            """),
            {**update, "_c": str(company_id), "_id": str(request["id"])},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError as e:
    return None, e
  return (pg_row(row) if row is not None else None), None


async def _link_transaction_to_settlement(session: AsyncSession, user_id: Any, company_id: Any, params: Mapping[str, Any]) -> bool:
  """Link the bank row to the settlement voucher with an optimistic lock on the pointer the route read (null for a free
  row, or the stale id of a reversed entry). False when the link did not land; the voucher stands either way."""
  from api.transactions import inbox_underlag

  previous = params.get("previousJournalEntryId")
  lock = "journal_entry_id IS NULL" if previous is None else "journal_entry_id = CAST(:prev AS uuid)"
  link = link_basis_columns("user_confirmed")
  error: DBAPIError | None = None
  linked: list[Any] = []
  try:
    async with session.begin_nested():
      linked = (
        await session.execute(
          text(f"""
            UPDATE transactions
               SET journal_entry_id = CAST(:je AS uuid), is_business = true, category = 'income_other', potential_invoice_id = NULL,
                   potential_supplier_invoice_id = NULL, potential_rot_rut_payout_request_id = NULL, reconciliation_method = NULL,
                   link_basis = :basis, link_evidence = CAST(:evidence AS jsonb)
             WHERE id = CAST(:tx AS uuid) AND company_id = CAST(:c AS uuid) AND {lock}
            RETURNING id
          """),
          {
            "je": params["journalEntryId"],
            "tx": str(params["transactionId"]),
            "c": str(company_id),
            "prev": str(previous) if previous is not None else None,
            # The caller named this bank row as the payout; the request scope says who.
            "basis": link["link_basis"],
            "evidence": json.dumps(link["link_evidence"]) if link["link_evidence"] is not None else None,
          },
        )
      ).all()
  except DBAPIError as e:
    error = e

  if error is not None or not linked:
    # Voucher booked and request settled, but the bank row is not linked: the user can still attach it via "Matcha
    # mot befintlig verifikation".
    log.error(
      "rot/rut payout settled but transaction link failed",
      **params["logContext"],
      journalEntryId=params["journalEntryId"],
      transactionId=str(params["transactionId"]),
      reason=pg_error_message(error) if error is not None else "optimistic lock returned 0 rows",
    )
    return False

  # An utbetalningsbesked pinned on the bank row becomes the voucher's underlag (BFL 5 kap 6 §).
  await inbox_underlag.propagate_underlag_for_booked_transaction(session, company_id, str(params["transactionId"]), params["journalEntryId"])

  await log_match_event(
    session,
    user_id,
    params["transactionId"],
    "matched",
    {
      "matchConfidence": 1.0,
      "matchMethod": "rot_rut_payout_manual_confirm",
      "newState": {"journal_entry_id": params["journalEntryId"], **params["logState"]},
    },
  )
  return True


async def _mirror_decided_amounts(session: AsyncSession, request_id: Any) -> None:
  """A fully paid begäran mirrors requested_amount onto every item's decided_amount."""
  items: list[Any] = []
  try:
    async with session.begin_nested():
      items = list(
        (
          await session.execute(
            text("SELECT id, requested_amount FROM rot_rut_payout_request_items WHERE request_id = CAST(:r AS uuid) ORDER BY created_at, id"),
            {"r": str(request_id)},
          )
        ).all()
      )
  except DBAPIError as e:
    log.warning("failed to fetch items for decided_amount mirror", payoutRequestId=str(request_id), message=pg_error_message(e))
  for item in items:
    try:
      async with session.begin_nested():
        await session.execute(text("UPDATE rot_rut_payout_request_items SET decided_amount = :a WHERE id = :id"), {"a": item.requested_amount, "id": item.id})
    except DBAPIError as e:
      log.warning("failed to mirror decided_amount onto item", itemId=str(item.id), message=pg_error_message(e))


def _payout_posting_context(transaction_id: Any) -> RotRutPostingContext:
  """payoutPostingContext: what the settle saw, for the posting port's event: a payout matched from a bank row names that
  row (the caller named it as the payout), a headless settle is the person's statement that Skatteverket paid."""
  if transaction_id:
    return {"link_basis": link_basis_columns("user_confirmed"), "bank_line": True}
  return {"link_basis": link_basis_columns("user_created"), "bank_line": False}


async def _leg_recognition(
  session: AsyncSession, company_id: Any, request: Mapping[str, Any], amount: float, payment_date: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
  """(the leg's recognition for rot_rut_entries, None), or (None, the settle's refusal)."""
  try:
    async with session.begin_nested():
      result = await get_payout_recognition(session, company_id, request, amount, payment_date)
  except Exception as e:
    return None, {"ok": False, "kind": "error", "error": e, "stage": "fetch"}
  if result.code is not None:
    return None, {"ok": False, "kind": "code", "code": result.code, "details": result.details}
  if result.recognition is None:
    return None, None
  return {"amount": result.recognition.amount, "lines": result.recognition.lines}, None


async def settle_rot_rut_payout_request(session: AsyncSession, user_id: Any, company_id: Any, params: Mapping[str, Any]) -> dict[str, Any]:
  """params (the TS names): requestId, paymentDate, amount?, bankAccount?, transactionId?, previousJournalEntryId?.

  {ok: True, request, journalEntryId, amount, fullyPaid} | {ok: False, kind: 'code', code, details?} |
  {ok: False, kind: 'error', error, stage: 'fetch' | 'book' | 'update', journalEntryId?}."""
  request_id = params["requestId"]
  # Typed by hand, the date is the day the money moved. A bank row brings its own.
  if not params.get("transactionId"):
    future_date = future_payment_date_refusal(params["paymentDate"])
    if future_date:
      return {"ok": False, "kind": "code", **future_date}

  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("SELECT * FROM rot_rut_payout_requests WHERE company_id = CAST(:c AS uuid) AND id = CAST(CAST(:id AS text) AS uuid)"),
            {"c": str(company_id), "id": request_id},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError as e:
    return {"ok": False, "kind": "error", "error": e, "stage": "fetch"}
  if row is None:
    return {"ok": False, "kind": "code", "code": "ROT_RUT_REQUEST_NOT_FOUND"}
  payout_request = pg_row(row)

  if not _is_settleable(payout_request):
    return {
      "ok": False,
      "kind": "code",
      "code": "ROT_RUT_SETTLE_INVALID_STATE",
      "details": {"status": payout_request["status"], "already_settled": bool(payout_request.get("settlement_journal_entry_id"))},
    }

  requested_total = _num(payout_request["requested_total"])
  amount = to_double(params["amount"]) if params.get("amount") is not None else _num(_expected(payout_request))

  # A partial settlement must follow a recorded beslut: otherwise partially_paid would bypass the PATCH lifecycle
  # rule that it requires decided_total.
  if amount < requested_total and payout_request.get("decided_total") is None:
    return {
      "ok": False,
      "kind": "code",
      "code": "ROT_RUT_SETTLE_INVALID_STATE",
      "details": {
        "status": payout_request["status"],
        "reason": "Delutbetalning kräver att Skatteverkets beslut registreras först (decided_total via PATCH).",
      },
    }

  # Never book more than Skatteverket can owe on this begäran (a larger bank row would drive 1513 into credit).
  expected_amount = round_ore_double(_num(_expected(payout_request)))
  if amount > expected_amount + 0.005:
    return {
      "ok": False,
      "kind": "code",
      "code": "ROT_RUT_SETTLE_AMOUNT_EXCEEDS",
      "details": {"amount": amount, "expected_amount": expected_amount, "status": payout_request["status"]},
    }

  fully_paid = amount >= requested_total
  # Partial payouts and reduced beslut keep their remainder on 1513; only a fully paid begäran clears its öre.
  ore_rounding = await get_payout_ore_rounding(session, company_id, payout_request, amount) if fully_paid else dict(NO_ROUNDING)
  # Kontantmetoden's second step: the share the customer's payment left unbooked is försäljning and moms now, never a 1513
  # credit.
  recognition, refusal = await _leg_recognition(session, company_id, payout_request, amount, params["paymentDate"])
  if refusal is not None:
    return refusal

  # The voucher is the accounting record: engine failure must block.
  try:
    async with session.begin_nested():
      entry = await rot_rut_entries.create_rot_rut_payout_entry(
        session,
        company_id,
        user_id,
        {
          "requestId": payout_request["id"],
          "requestName": payout_request["name"],
          "deductionType": payout_request["deduction_type"],
          "paymentDate": params["paymentDate"],
          "amount": amount,
          "oreRounding": ore_rounding["rounding"],
          "invoiceCount": ore_rounding["invoiceCount"],
          "bankAccount": params.get("bankAccount"),
          "recognition": recognition,
        },
        lambda: _payout_posting_context(params.get("transactionId")),
      )
    journal_entry_id = str(entry["id"])
  except Exception as engine_error:
    return {"ok": False, "kind": "error", "error": engine_error, "stage": "book"}

  updated, update_error = await _attach_settlement_voucher(session, company_id, payout_request, journal_entry_id, amount, fully_paid)
  if update_error is not None:
    # The voucher exists (immutable per BFL) but the request row didn't absorb the link: surface loudly, never unbook.
    log.error(
      "rot/rut payout entry booked but request update failed", error=repr(update_error), journalEntryId=journal_entry_id, payoutRequestId=str(request_id)
    )
    return {"ok": False, "kind": "error", "error": update_error, "stage": "update", "journalEntryId": journal_entry_id}
  if updated is None:
    log.error("rot/rut payout entry booked but request was settled concurrently", journalEntryId=journal_entry_id, payoutRequestId=str(request_id))
    return {
      "ok": False,
      "kind": "code",
      "code": "ROT_RUT_SETTLE_RACE",
      "details": {"journal_entry_id": journal_entry_id, "request_id": request_id},
    }

  transaction_id = params.get("transactionId")
  if transaction_id:
    linked = await _link_transaction_to_settlement(
      session,
      user_id,
      company_id,
      {
        "transactionId": transaction_id,
        "previousJournalEntryId": params.get("previousJournalEntryId"),
        "journalEntryId": journal_entry_id,
        "logState": {"rot_rut_payout_request_id": request_id, "request_status": updated["status"], "amount": amount},
        "logContext": {"payoutRequestId": str(request_id)},
      },
    )
    if not linked:
      return {
        "ok": False,
        "kind": "code",
        "code": "ROT_RUT_MATCH_TX_LINK_FAILED",
        "details": {"journal_entry_id": journal_entry_id, "request_id": request_id},
      }

  if fully_paid:
    await _mirror_decided_amounts(session, request_id)

  # The request is settled: every OTHER bank row still hinting at it is a dead suggestion.
  await clear_settled_invoice_suggestions(session, company_id, "rot_rut_payout_request", request_id, {"exceptTransactionId": transaction_id or None})

  log.info(
    "rot/rut payout settled",
    userId=str(user_id),
    payoutRequestId=str(request_id),
    journalEntryId=journal_entry_id,
    amount=amount,
    fullyPaid=fully_paid,
    transactionId=str(transaction_id) if transaction_id else None,
  )
  return {"ok": True, "request": updated, "journalEntryId": journal_entry_id, "amount": amount, "fullyPaid": fully_paid}


async def settle_rot_rut_payout_request_set(session: AsyncSession, user_id: Any, company_id: Any, params: Mapping[str, Any]) -> dict[str, Any]:
  """Several begäran paid by ONE bank transfer: one voucher (debit 19xx for the transfer, one 1513 credit per begäran),
  every request pointed at it, the row linked once. Refuses before booking unless every request is open and unsettled
  and the expected payouts (decided_total ?? requested_total each) sum to the transfer exactly.

  params: requestIds, paymentDate, amount, bankAccount?, transactionId?, previousJournalEntryId?."""
  request_ids = list(dict.fromkeys(params["requestIds"]))
  if not request_ids:
    return {"ok": False, "kind": "code", "code": "ROT_RUT_REQUEST_NOT_FOUND"}

  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text("SELECT * FROM rot_rut_payout_requests WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))"),
            {"c": str(company_id), "ids": [str(i) for i in request_ids]},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    return {"ok": False, "kind": "error", "error": e, "stage": "fetch"}
  by_id = {str(r["id"]): pg_row(r) for r in rows}
  missing = [i for i in request_ids if str(i) not in by_id]
  if missing:
    return {"ok": False, "kind": "code", "code": "ROT_RUT_REQUEST_NOT_FOUND", "details": {"request_ids": missing}}
  # Booking order follows the caller's order (largest first from the matcher).
  requests = [by_id[str(i)] for i in request_ids]

  blocked = next((r for r in requests if not _is_settleable(r)), None)
  if blocked is not None:
    return {
      "ok": False,
      "kind": "code",
      "code": "ROT_RUT_SETTLE_INVALID_STATE",
      "details": {"request_id": blocked["id"], "status": blocked["status"], "already_settled": bool(blocked.get("settlement_journal_entry_id"))},
    }

  legs: list[dict[str, Any]] = []
  for request in requests:
    leg_amount = round_ore_double(_num(_expected(request)))
    # Only a leg covering the requested total completes the begäran; a recorded lower beslut stays partially_paid.
    legs.append({"request": request, "amount": leg_amount, "fullyPaid": leg_amount >= _num(request["requested_total"])})
  expected_sum = 0.0
  for leg in legs:
    expected_sum += leg["amount"]
  expected_total = round_ore_double(expected_sum)
  amount = round_ore_double(to_double(params["amount"]))
  if abs(amount - expected_total) > 0.005:
    return {
      "ok": False,
      "kind": "code",
      "code": "ROT_RUT_SETTLE_SET_AMOUNT",
      "details": {"amount": amount, "expected_total": expected_total, "request_ids": request_ids},
    }

  ore_roundings = [await get_payout_ore_rounding(session, company_id, leg["request"], leg["amount"]) if leg["fullyPaid"] else dict(NO_ROUNDING) for leg in legs]
  # Same rule as the single path: kontantmetoden's second step per begäran.
  recognitions: list[dict[str, Any] | None] = []
  for leg in legs:
    recognition, refusal = await _leg_recognition(session, company_id, leg["request"], leg["amount"], params["paymentDate"])
    if refusal is not None:
      return refusal
    recognitions.append(recognition)

  try:
    async with session.begin_nested():
      entry = await rot_rut_entries.create_rot_rut_payout_set_entry(
        session,
        company_id,
        user_id,
        {
          "paymentDate": params["paymentDate"],
          "bankAccount": params.get("bankAccount"),
          "legs": [
            {
              "requestId": leg["request"]["id"],
              "requestName": leg["request"]["name"],
              "deductionType": leg["request"]["deduction_type"],
              "amount": leg["amount"],
              "oreRounding": ore_roundings[i]["rounding"],
              "invoiceCount": ore_roundings[i]["invoiceCount"],
              "recognition": recognitions[i],
            }
            for i, leg in enumerate(legs)
          ],
        },
        lambda: _payout_posting_context(params.get("transactionId")),
      )
    journal_entry_id = str(entry["id"])
  except Exception as engine_error:
    return {"ok": False, "kind": "error", "error": engine_error, "stage": "book"}

  # Every request absorbs the same voucher under its own CAS. A lost lock means that begäran was settled
  # concurrently by another voucher: say so loudly (naming the requests that did attach); never unbook.
  settled: list[dict[str, Any]] = []
  for leg in legs:
    updated, update_error = await _attach_settlement_voucher(session, company_id, leg["request"], journal_entry_id, leg["amount"], leg["fullyPaid"])
    if update_error is not None:
      log.error(
        "rot/rut payout set entry booked but request update failed",
        error=repr(update_error),
        journalEntryId=journal_entry_id,
        payoutRequestId=leg["request"]["id"],
        settledRequestIds=[r["id"] for r in settled],
      )
      return {"ok": False, "kind": "error", "error": update_error, "stage": "update", "journalEntryId": journal_entry_id}
    if updated is None:
      log.error(
        "rot/rut payout set entry booked but a request was settled concurrently",
        journalEntryId=journal_entry_id,
        payoutRequestId=leg["request"]["id"],
        settledRequestIds=[r["id"] for r in settled],
      )
      return {
        "ok": False,
        "kind": "code",
        "code": "ROT_RUT_SETTLE_RACE",
        "details": {"journal_entry_id": journal_entry_id, "request_id": leg["request"]["id"], "settled_request_ids": [r["id"] for r in settled]},
      }
    settled.append(updated)

  transaction_id = params.get("transactionId")
  if transaction_id:
    linked = await _link_transaction_to_settlement(
      session,
      user_id,
      company_id,
      {
        "transactionId": transaction_id,
        "previousJournalEntryId": params.get("previousJournalEntryId"),
        "journalEntryId": journal_entry_id,
        "logState": {"rot_rut_payout_request_ids": request_ids, "request_statuses": [r["status"] for r in settled], "amount": amount},
        "logContext": {"payoutRequestIds": [str(i) for i in request_ids]},
      },
    )
    if not linked:
      return {
        "ok": False,
        "kind": "code",
        "code": "ROT_RUT_MATCH_TX_LINK_FAILED",
        "details": {"journal_entry_id": journal_entry_id, "request_ids": request_ids},
      }

  # Every settled begäran carries a voucher now, so its sibling hints die either way; the item mirror is for the fully
  # paid ones only.
  for leg in legs:
    if leg["fullyPaid"]:
      await _mirror_decided_amounts(session, leg["request"]["id"])
    await clear_settled_invoice_suggestions(
      session, company_id, "rot_rut_payout_request", leg["request"]["id"], {"exceptTransactionId": transaction_id or None}
    )

  log.info(
    "rot/rut payout set settled",
    userId=str(user_id),
    payoutRequestIds=[str(i) for i in request_ids],
    journalEntryId=journal_entry_id,
    amount=amount,
    transactionId=str(transaction_id) if transaction_id else None,
  )
  return {"ok": True, "requests": settled, "journalEntryId": journal_entry_id, "amount": amount}


async def attach_rot_rut_payout_voucher(session: AsyncSession, company_id: Any, params: Mapping[str, Any]) -> dict[str, Any]:
  """attachRotRutPayoutVoucher: point a begäran at a payout verifikat booked outside the settle flow (a set-off on the
  skattekonto is Skatteverket's payout received there instead of the bank; its verifikat may still be a draft), with the settle's own
  writes (the CAS, the decided mirror, the hint sweep). params: requestId, journalEntryId, amount.

  {ok: True, request, fullyPaid} | {ok: False, kind: 'code', code} | {ok: False, kind: 'error', error}."""
  request_id = params["requestId"]
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text(f"SELECT {SETTLED_REQUEST_COLUMNS} FROM rot_rut_payout_requests WHERE company_id = CAST(:c AS uuid) AND id = CAST(CAST(:id AS text) AS uuid)"),
            {"c": str(company_id), "id": str(request_id)},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError as e:
    return {"ok": False, "kind": "error", "error": e}
  if row is None:
    return {"ok": False, "kind": "code", "code": "ROT_RUT_REQUEST_NOT_FOUND"}
  request = pg_row(row)
  if not _is_settleable(request):
    return {"ok": False, "kind": "code", "code": "ROT_RUT_SETTLE_INVALID_STATE"}

  amount = round_ore_double(_num(params["amount"]))
  fully_paid = amount >= _num(request["requested_total"])
  updated, error = await _attach_settlement_voucher(session, company_id, request, str(params["journalEntryId"]), amount, fully_paid)
  if error is not None:
    return {"ok": False, "kind": "error", "error": error}
  if updated is None:
    return {"ok": False, "kind": "code", "code": "ROT_RUT_SETTLE_RACE"}
  if fully_paid:
    await _mirror_decided_amounts(session, request_id)
  await clear_settled_invoice_suggestions(session, company_id, "rot_rut_payout_request", request_id, {"exceptTransactionId": None})
  return {"ok": True, "request": updated, "fullyPaid": fully_paid}
