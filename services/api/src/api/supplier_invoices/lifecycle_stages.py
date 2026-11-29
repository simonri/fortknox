"""Supplier-invoice lifecycle stages: port of src/lib/supplier-invoices/stages.ts and lifecycle-stages.ts (ported early
by purchasing.api.01 for GET /supplier-invoices/lifecycle).

Inköp shows the invoice as a flow, Inkommen → Registrerad → Attesterad → I betalfil → Betald → Avstämd. The stage is
DERIVED from what already exists (status, approved_at, an open payment batch, the paying bank row and the account's
sign-off) instead of adding states to SupplierInvoiceStatus.
"""

from collections.abc import Callable, Iterable, Sequence
from typing import Any, Literal, TypedDict

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_value

type SupplierInvoiceLadderStage = Literal["incoming", "registered", "approved", "in_file", "paid", "reconciled"]
type SupplierInvoiceStage = SupplierInvoiceLadderStage | Literal["credited"]

SUPPLIER_INVOICE_STAGES: tuple[SupplierInvoiceLadderStage, ...] = ("incoming", "registered", "approved", "in_file", "paid", "reconciled")

# Steps the system takes without the user.
AUTO_STAGES: frozenset[SupplierInvoiceLadderStage] = frozenset({"incoming", "paid", "reconciled"})


class StageInput(TypedDict):
  status: str
  approved_at: str | None
  is_credit_note: bool
  in_open_batch: bool  # in a payment batch that is neither cancelled nor settled
  reconciled: bool  # every paying bank row is signed off in a reconciliation through its date


class InvoiceLifecycle(TypedDict):
  stage: SupplierInvoiceStage
  approved_at: str | None
  batch: dict[str, str] | None
  paid: dict[str, str] | None
  reconciled_through: str | None


def derive_stage(i: StageInput) -> SupplierInvoiceStage:
  if i["is_credit_note"] or i["status"] in ("credited", "reversed"):
    return "credited"
  if i["status"] == "paid":
    return "reconciled" if i["reconciled"] else "paid"
  if i["in_open_batch"]:
    return "in_file"
  if i["approved_at"] or i["status"] == "approved":
    return "approved"
  # registered, overdue, partially_paid, disputed: still a debt awaiting attest.
  return "registered"


def stage_index(stage: SupplierInvoiceStage) -> int:
  """0-based position on the ladder; -1 for invoices that left it."""
  return -1 if stage == "credited" else SUPPLIER_INVOICE_STAGES.index(stage)


def stages_for(accounting_method: str | None) -> tuple[SupplierInvoiceLadderStage, ...]:
  """Kontantmetod companies do not attest (the debt is never booked before payment): their ladder skips Attesterad."""
  return tuple(s for s in SUPPLIER_INVOICE_STAGES if s != "approved") if accounting_method == "cash" else SUPPLIER_INVOICE_STAGES


def count_by_stage(lifecycles: Iterable[InvoiceLifecycle]) -> dict[str, int]:
  counts = {"incoming": 0, "registered": 0, "approved": 0, "in_file": 0, "paid": 0, "reconciled": 0, "credited": 0}
  for lifecycle in lifecycles:
    counts[lifecycle["stage"]] += 1
  return counts


IN_CHUNK = 150
_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  stmt = text(sql).bindparams(_IDS) if "ids" in params else text(sql)
  return [{k: pg_value(v) for k, v in dict(r).items()} for r in (await session.execute(stmt, params)).mappings()]


async def _in_chunks[T](ids: Sequence[str], run: Callable[[list[str]], Any]) -> list[T]:
  out: list[T] = []
  for i in range(0, len(ids), IN_CHUNK):
    out.extend(await run(list(ids[i : i + IN_CHUNK])))
  return out


async def compute_supplier_invoice_lifecycle(session: AsyncSession, company_id: Any, invoice_ids: Sequence[str] | None = None) -> dict[str, InvoiceLifecycle]:
  """The lifecycle of every supplier invoice of the company (or the first 150 of `invoice_ids`): one read wave, no
  writes. A failed read raises (the route answers 500)."""
  params: dict[str, Any] = {"c": company_id}
  where = "company_id = :c"
  if invoice_ids:
    where += " AND id = ANY(:ids)"
    params["ids"] = list(invoice_ids[:IN_CHUNK])
  invoices = await _rows(session, f"SELECT id, status, approved_at, is_credit_note FROM supplier_invoices WHERE {where}", params)
  if not invoices:
    return {}

  # Open batches: created, not cancelled. A paid invoice reads as paid regardless (derive_stage).
  batch_rows = await _rows(session, "SELECT id, created_at FROM supplier_payment_batches WHERE company_id = :c AND status = 'created'", {"c": company_id})
  batches = {b["id"]: b for b in batch_rows}

  batch_by_invoice: dict[str, dict[str, Any]] = {}
  if batches:

    async def items_of(chunk: list[str]) -> list[dict[str, Any]]:
      return await _rows(
        session,
        "SELECT batch_id, supplier_invoice_id FROM supplier_payment_batch_items WHERE company_id = :c AND batch_id = ANY(:ids)",
        {"c": company_id, "ids": chunk},
      )

    for item in await _in_chunks(list(batches), items_of):
      batch = batches.get(item["batch_id"])
      if batch is not None:
        batch_by_invoice[item["supplier_invoice_id"]] = batch

  # Paying bank rows, then the sign-offs that cover them.
  paid_ids = [i["id"] for i in invoices if i["status"] == "paid"]
  tx_by_invoice: dict[str, list[dict[str, Any]]] = {}
  signoff_by_account: dict[str, str] = {}
  if paid_ids:

    async def txs_of(chunk: list[str]) -> list[dict[str, Any]]:
      return await _rows(
        session,
        "SELECT id, supplier_invoice_id, date, cash_account_id FROM transactions WHERE company_id = :c AND supplier_invoice_id = ANY(:ids)",
        {"c": company_id, "ids": chunk},
      )

    txs: list[dict[str, Any]] = await _in_chunks(paid_ids, txs_of)
    for tx in txs:
      tx_by_invoice.setdefault(tx["supplier_invoice_id"], []).append(tx)
    if txs:
      signoffs = await _rows(
        session, "SELECT account_key, through_date FROM account_reconciliations WHERE company_id = :c AND reopened_at IS NULL", {"c": company_id}
      )
      for s in signoffs:
        prev = signoff_by_account.get(s["account_key"])
        if not prev or s["through_date"] > prev:
          signoff_by_account[s["account_key"]] = s["through_date"]

  result: dict[str, InvoiceLifecycle] = {}
  for inv in invoices:
    batch = batch_by_invoice.get(inv["id"])
    txs_for = tx_by_invoice.get(inv["id"], [])
    # The latest paying row decides the paid date; every row must be signed off for the invoice to count as reconciled.
    latest: dict[str, Any] | None = None
    for tx in txs_for:
      if latest is None or tx["date"] > latest["date"]:
        latest = tx
    reconciled_through: str | None = None
    if txs_for:
      covered: list[str | None] = []
      for tx in txs_for:
        through = signoff_by_account.get(f"bank:{tx['cash_account_id']}") if tx["cash_account_id"] else None
        covered.append(through if through and through >= tx["date"] else None)
      if all(c is not None for c in covered):
        lowest = covered[0]
        for c in covered:
          if c < lowest:  # type: ignore[operator]
            lowest = c
        reconciled_through = lowest
    result[inv["id"]] = {
      "stage": derive_stage(
        {
          "status": inv["status"],
          "approved_at": inv["approved_at"],
          "is_credit_note": inv["is_credit_note"],
          "in_open_batch": batch is not None,
          "reconciled": reconciled_through is not None,
        }
      ),
      "approved_at": inv["approved_at"],
      "batch": {"id": batch["id"], "created_at": batch["created_at"]} if batch is not None else None,
      "paid": {"transaction_id": latest["id"], "date": latest["date"]} if latest is not None else None,
      "reconciled_through": reconciled_through,
    }
  return result
