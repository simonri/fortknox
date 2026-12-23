"""Supplier-invoice lifecycle stages: port of src/lib/supplier-invoices/stages.ts and lifecycle-stages.ts (ported early
by purchasing.api.01 for GET /supplier-invoices/lifecycle).

Inköp shows the invoice as a flow, Inkommen → Registrerad → Attesterad → I betalfil → Betald → Avstämd. The stage is
DERIVED from what already exists (status, approved_at, an open payment batch or bank payment order, the paying bank row
and the account's sign-off) instead of adding states to SupplierInvoiceStatus.
"""

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, Literal, NotRequired, TypedDict

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_value
from api.common.dates import today_iso_stockholm
from api.supplier_invoices.attest_policy_read import load_accounting_method, load_attest_policy_on
from api.supplier_invoices.lifecycle import company_attests_supplier_invoices, is_overdue_payable
from api.supplier_invoices.reported_status import is_supplier_invoice_attested
from api.transactions.payments.order_status import OPEN_PAYMENT_ORDER_CANDIDATE_STATUSES, is_open_payment_order, payment_order_waits_for

type SupplierInvoiceLadderStage = Literal["incoming", "registered", "approved", "in_file", "paid", "reconciled"]
type SupplierInvoiceStage = SupplierInvoiceLadderStage | Literal["credited"]

SUPPLIER_INVOICE_STAGES: tuple[SupplierInvoiceLadderStage, ...] = ("incoming", "registered", "approved", "in_file", "paid", "reconciled")

# Steps the system takes without the user.
AUTO_STAGES: frozenset[SupplierInvoiceLadderStage] = frozenset({"incoming", "paid", "reconciled"})


class StageInput(TypedDict):
  status: str
  approved_at: str | None
  is_credit_note: bool
  # Covered by a payment instruction that is still open: a payment file batch that is neither cancelled nor settled, or a
  # bank payment order that is open (is_open_payment_order). Same step on the ladder, two kinds of evidence.
  in_open_batch: bool
  reconciled: bool  # every paying bank row is signed off in a reconciliation through its date
  # The company's method and whether its attest policy is on, which pick its ladder (stages_for). An omitted method reads
  # as faktureringsmetoden, an omitted policy as off.
  accounting_method: NotRequired[str | None]
  attest_policy_on: NotRequired[bool | None]


class PaymentOrderInstruction(TypedDict):
  id: str
  status: str
  created_at: str
  provider_status: str | None  # what the bank last said, e.g. RCVD for a payment at the bank that nobody has signed
  provider_error_code: str | None


class OpenPaymentInstruction(TypedDict):
  """The open payment instructions covering an invoice, the evidence for the in_file step. At most one of the two is set
  in practice: the database refuses a file item for an invoice with an open order, and the other way round."""

  batch: dict[str, str] | None
  payment_order: PaymentOrderInstruction | None


class InvoiceLifecycle(OpenPaymentInstruction):
  stage: SupplierInvoiceStage
  approved_at: str | None
  paid: dict[str, str] | None
  reconciled_through: str | None


def derive_stage(i: StageInput) -> SupplierInvoiceStage:
  """The invoice's step, always one on the company's own ladder (stages_for)."""
  if i["is_credit_note"] or i["status"] in ("credited", "reversed"):
    return "credited"
  if i["status"] == "paid":
    return "reconciled" if i["reconciled"] else "paid"
  if i["in_open_batch"]:
    return "in_file"
  # An attest where the company has no attest step (kontantmetoden, #93, or no attest policy; given before a switch, or
  # through the API) has no step on its ladder: the invoice is still registered and waiting for its payment.
  if is_supplier_invoice_attested(i) and company_attests_supplier_invoices(i.get("accounting_method"), i.get("attest_policy_on")):
    return "approved"
  # registered, overdue, partially_paid, disputed: still a debt awaiting attest or payment.
  return "registered"


def stage_index(stage: SupplierInvoiceStage) -> int:
  """0-based position on the ladder; -1 for invoices that left it."""
  return -1 if stage == "credited" else SUPPLIER_INVOICE_STAGES.index(stage)


def stages_for(accounting_method: str | None, attest_policy_on: bool | None) -> tuple[SupplierInvoiceLadderStage, ...]:
  """Only a company with an attest step (company_attests_supplier_invoices) shows Attesterad; every other ladder skips it."""
  if company_attests_supplier_invoices(accounting_method, attest_policy_on):
    return SUPPLIER_INVOICE_STAGES
  return tuple(s for s in SUPPLIER_INVOICE_STAGES if s != "approved")


# What a person deciding what to pay is told about an unsettled invoice a payment instruction already covers.
# bank_payment: a bank payment order has gone to the bank. bank_payment_unsigned: one is open and waits for a person, so
# every payment channel refuses the invoice but nothing is paid until someone signs (crm#1925). bank_entered: a person
# ticked "Inlagd i banken" and the invoice has not fallen due (crm#1824). payment_file: it sits in a generated payment
# file, which may or may not have reached the bank.
type OpenPaymentMarker = Literal["bank_payment", "bank_payment_unsigned", "bank_entered", "payment_file"]

# Nothing left to pay on these: no payment instruction is relevant to them.
SETTLED_SUPPLIER_INVOICE_STATUSES: tuple[str, ...] = ("paid", "credited", "reversed")


def has_open_bank_payment_order(marker: OpenPaymentMarker | None) -> bool:
  """An open bank payment order covers the invoice, at the bank or still waiting for its signature: no new payment is
  offered while one stands."""
  return marker in ("bank_payment", "bank_payment_unsigned")


def bank_entered_holds(invoice: Mapping[str, Any], today: str) -> bool:
  """The "Inlagd i banken" tick stands for a payment under way: set, and the invoice has not fallen due (crm#1824). The
  tick is a person's word, so an invoice still unpaid after its due date is back among what waits to be paid. Fallen due
  is the stored 'overdue' status, or the nightly flip's own predicate, which also covers a part-paid invoice and the
  hours before the flip."""
  if not invoice.get("bank_entered_at"):
    return False
  if invoice.get("is_credit_note") or invoice["status"] in SETTLED_SUPPLIER_INVOICE_STATUSES:
    return False
  if invoice["status"] == "overdue":
    return False
  if not invoice.get("due_date"):
    return True
  remaining = invoice.get("remaining_amount")
  return not is_overdue_payable(
    {
      "due_date": invoice["due_date"],
      # A caller that did not read the amount asks about an unsettled invoice: something is left.
      "remaining_amount": math.inf if remaining is None else remaining,
      "is_credit_note": invoice.get("is_credit_note"),
    },
    today,
  )


def open_payment_marker(invoice: Mapping[str, Any], today: str | None = None) -> OpenPaymentMarker | None:
  """The marker of an invoice (with its `open_payment`), the strongest evidence first: a bank payment order, a standing
  "Inlagd i banken" tick, a payment file. A tick beside a file reads as the tick: the person says the payment is at the
  bank, which a file cannot tell."""
  if invoice.get("is_credit_note") or invoice["status"] in SETTLED_SUPPLIER_INVOICE_STATUSES:
    return None
  open_payment = invoice.get("open_payment") or {}
  if order := open_payment.get("payment_order"):
    return "bank_payment_unsigned" if payment_order_waits_for(order) else "bank_payment"
  if bank_entered_holds(invoice, today or today_iso_stockholm()):
    return "bank_entered"
  return "payment_file" if open_payment.get("batch") else None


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


async def load_open_payment_instructions(session: AsyncSession, company_id: Any, invoice_ids: Sequence[str]) -> dict[str, OpenPaymentInstruction]:
  """The open payment instructions covering these invoices, by invoice id (invoices nothing covers are left out). The one
  reading of "in payment": the lifecycle stage, the supplier invoice list, the agent's list and v1's (crm#1282).

  A payment file is open while its batch is 'created'. A bank payment order is open by is_open_payment_order, the rule the
  database uses to refuse a second order or a file for the invoice. A failed read raises."""
  ids = list(dict.fromkeys(str(i) for i in invoice_ids))
  out: dict[str, OpenPaymentInstruction] = {}

  def entry(invoice_id: str) -> OpenPaymentInstruction:
    return out.setdefault(invoice_id, {"batch": None, "payment_order": None})

  async def items_of(chunk: list[str]) -> list[dict[str, Any]]:
    return await _rows(
      session,
      """SELECT i.supplier_invoice_id, b.id, b.created_at
           FROM supplier_payment_batch_items i JOIN supplier_payment_batches b ON b.id = i.batch_id AND b.company_id = i.company_id
          WHERE i.company_id = :c AND i.supplier_invoice_id = ANY(:ids) AND b.status = 'created'""",
      {"c": company_id, "ids": chunk},
    )

  items: list[dict[str, Any]] = await _in_chunks(ids, items_of)
  for item in items:
    current = entry(item["supplier_invoice_id"])
    # The newest open file when an invoice sits in several.
    if current["batch"] is None or item["created_at"] > current["batch"]["created_at"]:
      current["batch"] = {"id": item["id"], "created_at": item["created_at"]}

  async def orders_of(chunk: list[str]) -> list[dict[str, Any]]:
    return await _rows(
      session,
      """SELECT id, supplier_invoice_id, status, created_at, supplier_invoice_payment_id, provider_status, provider_error_code
           FROM payment_orders WHERE company_id = :c AND supplier_invoice_id = ANY(:ids) AND status = ANY(:statuses)""",
      {"c": company_id, "ids": chunk, "statuses": list(OPEN_PAYMENT_ORDER_CANDIDATE_STATUSES)},
    )

  orders: list[dict[str, Any]] = await _in_chunks(ids, orders_of)
  for order in orders:
    if is_open_payment_order(order):
      entry(order["supplier_invoice_id"])["payment_order"] = {
        "id": order["id"],
        "status": order["status"],
        "created_at": order["created_at"],
        "provider_status": order["provider_status"],
        "provider_error_code": order["provider_error_code"],
      }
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

  # Open files and open bank payment orders. A paid invoice still in an old file reads as paid regardless (derive_stage); an
  # order only counts while the invoice is unpaid: an executed one counts until its debit is matched to the invoice.
  instructions = await load_open_payment_instructions(session, company_id, [i["id"] for i in invoices])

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

  # Only faktureringsmetoden with the attest policy on has an attest step, so the method and the policy are read when an
  # invoice carries an attest, the one stage they change.
  accounting_method: str | None = None
  attest_policy_on = False
  if any(is_supplier_invoice_attested(i) for i in invoices):
    accounting_method = await load_accounting_method(session, company_id)
    attest_policy_on = await load_attest_policy_on(session, company_id)

  result: dict[str, InvoiceLifecycle] = {}
  for inv in invoices:
    instruction = instructions.get(inv["id"])
    batch = instruction["batch"] if instruction else None
    order = instruction["payment_order"] if instruction and inv["status"] != "paid" else None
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
          "in_open_batch": batch is not None or order is not None,
          "reconciled": reconciled_through is not None,
          "accounting_method": accounting_method,
          "attest_policy_on": attest_policy_on,
        }
      ),
      "approved_at": inv["approved_at"],
      "batch": batch,
      "payment_order": order,
      "paid": {"transaction_id": latest["id"], "date": latest["date"]} if latest is not None else None,
      "reconciled_through": reconciled_through,
    }
  return result
