"""Supplier payment batches (betalfil) as operations: port of src/lib/payments/batch-operations.ts, the
OperationOutcome services behind lib/operations/supplier-payment-batches.ts and the dashboard routes under
/supplier-invoices/payment-batches, so the UI, v1 and MCP run the same rules.

The rules themselves (eligibility, debtor resolution, the transactional create RPC, the deterministic pain.001
or LB render) stay in batch_service and batch_eligibility; this module adds the doors' needs: dry runs that write nothing,
the not-found / already-cancelled answers as registry codes, and the reads shared by the list and detail views.

Authorization mirrors the dashboard: creating, cancelling and downloading a batch is open to every non-viewer member
(the dashboard routes gate with requireWrite, not requireAdmin), so no require_company_admin here. A batch only
produces a file; nothing leaves the company's account until someone with access to the company's bank uploads and
signs it there.
"""

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.service import OperationOutcome
from api.money import to_double
from api.public_v1 import service as v1
from api.transactions.payments.batch_service import (
  LB_BANK_ACCOUNT_PAYEE,
  SWEDBANK_ISO2_GIRO_PAYEE,
  batch_file_bytes,
  create_supplier_payment_batch,
  payee_fingerprint,
  plan_supplier_payment_batch,
  render_supplier_payment_batch_file,
)
from api.transactions.payments.paying_account import paying_account_missing_sv
from api.transactions.payments.supplier_payee import format_payee_label

_ORE_TOLERANCE = 0.005
_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))


@dataclass(frozen=True, slots=True)
class PaymentBatchOperationContext:
  """lib/operations/types.ts OperationContext."""

  session: AsyncSession
  company_id: UUID | str
  user_id: UUID | str
  log: Any = None


_FILE_FORM_REFUSALS_SV = {
  SWEDBANK_ISO2_GIRO_PAYEE: (
    "Swedbanks ISO 2.0-avtal betalar bara till bankkonton, inte till bankgiro eller plusgiro. "
    + "Betalningar dit kräver Swedbanks ISO 1.0-avtal för leverantörsbetalningar, och betalfiler för det avtalet kan inte skapas här ännu. "
    + "Ta bort de fakturorna ur betalfilen och betala dem med Betala via banken eller i internetbanken."
  ),
  LB_BANK_ACCOUNT_PAYEE: (
    "Företagets bank tar bara emot Bankgirots LB-fil, och LB-filen härifrån betalar bara till bankgiro och plusgiro. "
    + "Ta bort fakturorna till bankkonton ur betalfilen och betala dem i internetbanken."
  ),
}


def _create_failure(result: Mapping[str, Any]) -> OperationOutcome:
  """A create/plan refusal as the registry code and details the dashboard has always answered."""
  match result["code"]:
    case "debtor_incomplete":
      # An IBAN or BIC refusal names the paying account and where to fill it in.
      if result.get("account") and result["missing"] in ("iban", "bic"):
        return OperationOutcome(
          ok=False,
          code="SI_BATCH_DEBTOR_INCOMPLETE",
          message_sv=paying_account_missing_sv(result["missing"], result["account"]),
          details={"missing": result["missing"], "account": result["account"]},
        )
      return OperationOutcome(ok=False, code="SI_BATCH_DEBTOR_INCOMPLETE", details={"missing": result["missing"]})
    case "ineligible":
      # Only a refusal of the bank's file form says what to do instead; any other reason keeps the registry sentence that points
      # at the details.
      for reason, message_sv in _FILE_FORM_REFUSALS_SV.items():
        if all(line["reason"] == reason for line in result["details"]):
          return OperationOutcome(ok=False, code="SI_BATCH_INELIGIBLE_INVOICE", message_sv=message_sv, details={"invoices": result["details"]})
      return OperationOutcome(ok=False, code="SI_BATCH_INELIGIBLE_INVOICE", details={"invoices": result["details"]})
    case "invalid_amount":
      return OperationOutcome(ok=False, code="SI_BATCH_INVALID_AMOUNT", details={"invoices": result["details"]})
    case "amount_exceeds_remaining":
      return OperationOutcome(ok=False, code="SI_BATCH_AMOUNT_EXCEEDS_REMAINING", details={"invoices": result["details"]})
    case "already_batched":
      return OperationOutcome(ok=False, code="SI_BATCH_DUPLICATE_INVOICE", details={"invoices": result["details"]})
    case "payee_changed":
      names = ", ".join(dict.fromkeys(line["supplier_name"] for line in result["details"]))
      return OperationOutcome(
        ok=False,
        code="SI_BATCH_PAYEE_CHANGED",
        message_sv=(
          f"Betalningsuppgifterna eller beloppet för {names} har ändrats sedan betalfilen förbereddes. Förbered betalfilen igen och kontrollera mottagaren."
        ),
        details={"invoices": result["details"]},
      )
    case _:
      return OperationOutcome(ok=False, code="SI_BATCH_CREATE_FAILED")


def payee_of(item: Mapping[str, Any]) -> dict[str, str]:
  """The payee a stored item routes to, for its display label."""
  if item["payee_type"] == "bankgiro":
    return {"type": "bankgiro", "bankgiro": item.get("payee_bankgiro") or ""}
  if item["payee_type"] == "plusgiro":
    return {"type": "plusgiro", "plusgiro": item.get("payee_plusgiro") or ""}
  return {"type": "bank_account", "clearing": item.get("payee_clearing") or "", "account": item.get("payee_account") or ""}


def staged_payee_label(payee: Mapping[str, str]) -> str:
  """The payee as a staged preview shows it. Bankgiro and plusgiro are company numbers and show in full; a bank
  account shows the clearing number and the last four digits only, because a personkonto number is the holder's
  personnummer and the preview is stored with the pending operation."""
  if payee["type"] != "bank_account":
    return format_payee_label(payee)
  return f"{payee['clearing']} ****{payee['account'][-4:]}"


def plan_preview(plan: Mapping[str, Any]) -> dict[str, Any]:
  """The dry-run answer for a create: the batch the commit would write, without id or MsgId."""
  warnings = plan["warnings"]
  file_form = "a Bankgirot LB file, the only form the company's bank takes" if plan["format"] == "bg_lb" else "pain.001"
  return {
    "format": plan["format"],
    "currency": "SEK",
    "item_count": len(plan["items"]),
    "total_amount": plan["total_amount"],
    "debtor": {"name": plan["debtor"]["name"], "iban": plan["debtor"]["iban"], "bic": plan["debtor"]["bic"]},
    "items": [
      {
        "supplier_invoice_id": item["supplier_invoice_id"],
        "amount": item["amount"],
        "payment_date": item["payment_date"],
        "payee_name": item["payee_name"],
        "payee": {"type": item["payee_type"], "label": staged_payee_label(payee_of(item)), "fingerprint": payee_fingerprint(payee_of(item))},
        "reference": {"type": item["reference_type"], "value": item["reference"]},
        "warnings": warnings[index] if index < len(warnings) else [],
      }
      for index, item in enumerate(plan["items"])
    ],
    "note": (
      "Nothing is created yet. The live call re-checks every invoice, creates the batch and mints its MsgId; "
      + f"the file ({file_form}) is then downloaded and uploaded to the bank, where the payment is signed. No verifikat is posted."
    ),
  }


async def create_payment_batch(ctx: PaymentBatchOperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """Create a payment batch. The dry run runs every check the commit runs (debtor, eligibility, amounts, the
  active-batch collision) and writes nothing: no RPC, no id, no MsgId."""
  if dry_run:
    planned = await plan_supplier_payment_batch(ctx.session, ctx.company_id, input_)
    if not planned["ok"]:
      return _create_failure(planned)
    return OperationOutcome(ok=True, dry_run=True, preview=plan_preview(planned["plan"]))
  result = await create_supplier_payment_batch(ctx.session, ctx.company_id, ctx.user_id, input_)
  if not result["ok"]:
    return _create_failure(result)
  return OperationOutcome(ok=True, data=result["batch"], created=True)


async def _row(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> dict[str, Any] | None:
  """`.single()` / `.maybeSingle()` with the error ignored: a malformed id reads as no row, as PostgREST's 22P02 did."""
  try:
    async with session.begin_nested():
      row = (await session.execute(text(sql), params)).mappings().first()
  except DBAPIError:
    return None
  return dict(row) if row is not None else None


async def cancel_payment_batch(ctx: PaymentBatchOperationContext, batch_id: str, *, dry_run: bool) -> OperationOutcome:
  """Cancel a batch. Compare-and-set on status='created' so two racing cancels resolve to exactly one winner; the
  loser gets SI_BATCH_ALREADY_CANCELLED. Cancelling only changes what Fortknox will re-serve: a file already uploaded
  to the bank is not recalled by this."""
  session, company_id = ctx.session, ctx.company_id
  params = {"id": batch_id, "c": company_id}

  if dry_run:
    existing = await _row(
      session,
      "SELECT id, status, item_count, total_amount, download_count FROM supplier_payment_batches WHERE id = CAST(:id AS uuid) AND company_id = :c",
      params,
    )
    if existing is None:
      return OperationOutcome(ok=False, code="SI_BATCH_NOT_FOUND")
    if existing["status"] != "created":
      return OperationOutcome(ok=False, code="SI_BATCH_ALREADY_CANCELLED")
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "supplier_payment_batch_id": existing["id"],
        "status": {"from": "created", "to": "cancelled"},
        "item_count": existing["item_count"],
        "total_amount": existing["total_amount"],
        "file_downloaded": (existing["download_count"] or 0) > 0,
        "note": (
          "Cancelling stops Fortknox from serving the file again and frees its invoices for a new batch. "
          + "A file already uploaded to the bank is NOT recalled: stop the payment in the bank too."
        ),
      },
    )

  cancelled = await _row(
    session,
    """
    UPDATE supplier_payment_batches SET status = 'cancelled', cancelled_at = :now, cancelled_by = :u
    WHERE id = CAST(:id AS uuid) AND company_id = :c AND status = 'created'
    RETURNING id, status, cancelled_at
    """,
    {**params, "now": datetime.now(UTC), "u": ctx.user_id},
  )
  if cancelled is not None:
    return OperationOutcome(ok=True, data=cancelled)

  existing = await _row(session, "SELECT id, status FROM supplier_payment_batches WHERE id = CAST(:id AS uuid) AND company_id = :c", params)
  if existing is None:
    return OperationOutcome(ok=False, code="SI_BATCH_NOT_FOUND")
  return OperationOutcome(ok=False, code="SI_BATCH_ALREADY_CANCELLED")


async def get_payment_batch(ctx: PaymentBatchOperationContext, batch_id: str) -> OperationOutcome:
  """One batch with its items joined to the live invoice state (status + remaining), so settlement shows per line
  without any stored progress that could go stale: `{"batch", "items"}`, each item carrying `invoice` (or None)."""
  session, company_id = ctx.session, ctx.company_id
  batch = await _row(session, "SELECT * FROM supplier_payment_batches WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": batch_id, "c": company_id})
  if batch is None:
    return OperationOutcome(ok=False, code="SI_BATCH_NOT_FOUND")

  rows = (
    await session.execute(
      text("""
        SELECT i.*, si.id AS invoice_id_, si.status AS invoice_status, si.remaining_amount AS invoice_remaining_amount,
               si.supplier_invoice_number AS invoice_supplier_invoice_number, si.arrival_number AS invoice_arrival_number
        FROM supplier_payment_batch_items i
        LEFT JOIN supplier_invoices si ON si.id = i.supplier_invoice_id AND si.company_id = :c
        WHERE i.batch_id = CAST(:id AS uuid) AND i.company_id = :c
        ORDER BY i.created_at ASC
      """),
      {"id": batch_id, "c": company_id},
    )
  ).mappings()
  items: list[dict[str, Any]] = []
  for row in rows:
    item = {k: v for k, v in row.items() if not k.startswith("invoice_")}
    item["invoice"] = (
      None
      if row["invoice_id_"] is None
      else {
        "id": row["invoice_id_"],
        "status": row["invoice_status"],
        "remaining_amount": row["invoice_remaining_amount"],
        "supplier_invoice_number": row["invoice_supplier_invoice_number"],
        "arrival_number": row["invoice_arrival_number"],
      }
    )
    items.append(item)
  return OperationOutcome(ok=True, data={"batch": batch, "items": items})


@dataclass(frozen=True, slots=True)
class BatchProgress:
  """settled_counts: batch id -> number of member invoices with nothing left to pay; invoice_ids_by_batch: batch id
  -> member invoice ids, in item order."""

  settled_counts: dict[str, int]
  invoice_ids_by_batch: dict[str, list[str]]


async def load_batch_progress(session: AsyncSession, company_id: UUID | str, batch_ids: Sequence[str]) -> BatchProgress:
  """Settlement progress for a page of batches, derived from the live invoice rows (never stored): settled =
  remaining_amount at or under the öre epsilon. The TS paged past PostgREST's 1000-row cap (ordered by item id); one
  statement reads them all here."""
  settled_counts: dict[str, int] = {}
  invoice_ids_by_batch: dict[str, list[str]] = {}
  if not batch_ids:
    return BatchProgress(settled_counts, invoice_ids_by_batch)

  rows = (
    await session.execute(
      text("""
        SELECT i.batch_id::text AS batch_id, i.supplier_invoice_id::text AS supplier_invoice_id, si.id AS invoice_id, si.remaining_amount
        FROM supplier_payment_batch_items i
        LEFT JOIN supplier_invoices si ON si.id = i.supplier_invoice_id AND si.company_id = :c
        WHERE i.company_id = :c AND i.batch_id = ANY(:ids)
        ORDER BY i.id ASC
      """).bindparams(_IDS),
      {"c": company_id, "ids": [str(b) for b in batch_ids]},
    )
  ).mappings()
  for item in rows:
    if item["invoice_id"] is not None and to_double(item["remaining_amount"]) <= _ORE_TOLERANCE:
      settled_counts[item["batch_id"]] = settled_counts.get(item["batch_id"], 0) + 1
    invoice_ids_by_batch.setdefault(item["batch_id"], []).append(item["supplier_invoice_id"])
  return BatchProgress(settled_counts, invoice_ids_by_batch)


def _cursor_row(row: Mapping[str, Any]) -> dict[str, Any]:
  """A batch row as the `{created_at, id}` PostgREST text the v1 cursor encodes."""
  created = row["created_at"]
  if isinstance(created, datetime):
    created = created.isoformat()
  return {**row, "created_at": created, "id": str(row["id"])}


async def list_payment_batches(ctx: PaymentBatchOperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """Newest first, keyset-paginated on (created_at, id). A stale or corrupt cursor starts over. `input_`: `status`
  ('created' | 'cancelled' | 'all'), `limit`, `cursor?`. Answers `{"batches", "progress", "next_cursor"}`."""
  session, company_id = ctx.session, ctx.company_id
  decoded = v1.decode_default_cursor(input_.get("cursor"))
  limit = int(input_["limit"])

  where = ["company_id = :c"]
  params: dict[str, Any] = {"c": company_id, "limit": limit + 1}
  if input_["status"] != "all":
    where.append("status = :status")
    params["status"] = input_["status"]
  if decoded:
    where.append("(created_at < CAST(CAST(:ts AS text) AS timestamptz) OR (created_at = CAST(CAST(:ts AS text) AS timestamptz) AND id < CAST(:cid AS uuid)))")
    params["ts"] = decoded["ts"]
    params["cid"] = decoded["id"]
  try:
    async with session.begin_nested():
      rows = [
        dict(r)
        for r in (
          await session.execute(
            text(f"SELECT * FROM supplier_payment_batches WHERE {' AND '.join(where)} ORDER BY created_at DESC, id DESC LIMIT :limit"), params
          )
        ).mappings()
      ]
  except DBAPIError as error:
    return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=error)

  next_cursor = v1.next_cursor_from_page([_cursor_row(r) for r in rows], limit)
  page = rows[:limit]
  progress = await load_batch_progress(session, company_id, [str(batch["id"]) for batch in page])
  return OperationOutcome(ok=True, data={"batches": page, "progress": progress, "next_cursor": next_cursor})


async def download_payment_batch_file(ctx: PaymentBatchOperationContext, batch_id: str) -> OperationOutcome:
  """Render a batch's file for download and stamp the download on the batch (file_generated_at, download_count). The
  file regenerates deterministically from the stored rows: msg_id and created_at were fixed at creation, so every
  download is byte-identical and the bank's duplicate detection (keyed on MsgId) stays meaningful. The stamp is
  bookkeeping about the batch, so a failed stamp never withholds the file. Answers `{"batch", "content",
  "content_type", "filename", "charset", "sha256", "download_count"}`, the sha256 over the bytes as encoded for the bank."""
  session, company_id = ctx.session, ctx.company_id
  params = {"id": batch_id, "c": company_id}
  batch = await _row(session, "SELECT * FROM supplier_payment_batches WHERE id = CAST(:id AS uuid) AND company_id = :c", params)
  if batch is None:
    return OperationOutcome(ok=False, code="SI_BATCH_NOT_FOUND")
  if batch["status"] == "cancelled":
    return OperationOutcome(ok=False, code="SI_BATCH_CANCELLED")

  items = [
    dict(r)
    for r in (
      await session.execute(
        text("SELECT * FROM supplier_payment_batch_items WHERE batch_id = CAST(:id AS uuid) AND company_id = :c ORDER BY created_at ASC"), params
      )
    ).mappings()
  ]
  if not items:
    return OperationOutcome(ok=False, code="SI_BATCH_NOT_FOUND")

  rendered = render_supplier_payment_batch_file(batch, items)
  download_count = (batch["download_count"] or 0) + 1

  try:
    async with session.begin_nested():
      await session.execute(
        text("UPDATE supplier_payment_batches SET file_generated_at = :now, download_count = :n WHERE id = CAST(:id AS uuid) AND company_id = :c"),
        {**params, "now": datetime.now(UTC), "n": download_count},
      )
  except DBAPIError:
    pass  # the TS awaited the update without reading its error

  return OperationOutcome(
    ok=True,
    data={
      "batch": batch,
      "content": rendered["content"],
      "content_type": rendered["content_type"],
      "filename": rendered["filename"],
      "charset": rendered["charset"],
      "sha256": hashlib.sha256(batch_file_bytes(rendered)).hexdigest(),
      "download_count": download_count,
    },
  )
