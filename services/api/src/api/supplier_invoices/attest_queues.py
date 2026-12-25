"""The two queues the attest policy puts a company's supplier invoices in, as the one who pays sees them, and what a
company has to pay: port of src/lib/supplier-invoices/attest-queues.ts.

A company the policy governs (policy on, faktureringsmetoden) has two queues: waiting for attest (the policy holds the
invoice back and it can still be attested) and ready to pay (everything else that waits to be paid, to_pay.py: attested,
or below the policy's threshold). The byrå client list's two columns count them, and the client's Att göra Betala row
counts the same ready invoices (load_to_pay_queue), less the ones Att göra shows under a failed payment instead. A
company without a policy has no queues: there an approval is one click by whoever pays, nobody waits on it.

A queue is {count, next_due (the earliest due date, ISO, None when empty), overdue (how many have fallen due)}.
"""

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.supplier_invoices.attest_policy import payment_waits_for_attest
from api.supplier_invoices.attest_policy_read import invoice_facts, load_accounting_method, load_attest_policy, read_rows, to_policy
from api.supplier_invoices.lifecycle import FULLY_PAID_EPSILON, can_approve_supplier_invoice, company_attests_supplier_invoices, is_overdue_payable
from api.supplier_invoices.lifecycle_stages import bank_entered_holds
from api.supplier_invoices.to_pay import waits_to_be_paid
from api.transactions.payments.batch_eligibility import PAYABLE_SUPPLIER_INVOICE_STATUSES
from api.transactions.payments.order_status import OPEN_PAYMENT_ORDER_CANDIDATE_STATUSES, is_open_payment_order

type AttestQueueKind = Literal["waiting", "ready"]

type LeaveOut = Callable[[], Awaitable[Collection[str]]]
"""Invoice ids another row already shows, left out of ready: Att göra passes what its payment_failed row lists, so one
payment is one row there. Read only when some invoice could be ready. The byrå client list passes nothing: there a
failed payment is simply still to pay."""

# The company ids and invoice ids of one payment order read, together.
_READ_CHUNK = 150


class AttestQueue(TypedDict):
  count: int
  next_due: str | None
  overdue: int


class AttestQueues(TypedDict):
  waiting: AttestQueue
  ready: AttestQueue


class ToPayQueue(TypedDict):
  queue: AttestQueue


class PaymentOrderRead(TypedDict):
  company_ids: list[str]
  invoice_ids: list[str]


def attest_queue_of(policy: Mapping[str, Any], accounting_method: str | None, invoice: Mapping[str, Any], left_out: bool) -> AttestQueueKind | None:
  """The queue an invoice sits in, or None. `left_out`: an open bank payment covers it, or the caller leaves it to
  another row."""
  if not company_attests_supplier_invoices(accounting_method, policy["enabled"]):
    return None
  if payment_waits_for_attest(policy, accounting_method, invoice):
    return "waiting" if invoice["remaining_amount"] > FULLY_PAID_EPSILON and can_approve_supplier_invoice(invoice) else None
  return "ready" if waits_to_be_paid(invoice, at_the_bank=left_out, waits_for_attest=False) else None


def _empty_queue() -> AttestQueue:
  return {"count": 0, "next_due": None, "overdue": 0}


def _add_to_queue(queue: AttestQueue, invoice: Mapping[str, Any], today: str) -> None:
  queue["count"] += 1
  if queue["next_due"] is None or invoice["due_date"] < queue["next_due"]:
    queue["next_due"] = invoice["due_date"]
  if is_overdue_payable(invoice, today):
    queue["overdue"] += 1


def payment_order_read_chunks(invoice_ids_by_company: Mapping[str, Sequence[str]], cap: int = _READ_CHUNK) -> list[PaymentOrderRead]:
  """The id lists of each payment order read, company ids and invoice ids together at most `cap`. One company's
  invoices may span reads."""
  reads: list[PaymentOrderRead] = []
  current: PaymentOrderRead = {"company_ids": [], "invoice_ids": []}

  def used() -> int:
    return len(current["company_ids"]) + len(current["invoice_ids"])

  for company_id, ids in invoice_ids_by_company.items():
    rest = list(ids)
    while rest:
      # Room for this company's id and at least one invoice id, else a new read.
      if cap - used() < 2:
        reads.append(current)
        current = {"company_ids": [], "invoice_ids": []}
      take = cap - used() - 1
      current["company_ids"].append(company_id)
      current["invoice_ids"].extend(rest[:take])
      rest = rest[take:]
  if used() > 0:
    reads.append(current)
  return reads


async def load_attest_queues(
  session: AsyncSession, company_ids: Sequence[UUID | str], today: str, *, leave_out: LeaveOut | None = None
) -> dict[str, AttestQueues]:
  """The attest queues of each of `company_ids` whose attest policy is on and that keep faktureringsmetoden; a company
  missing from the result has no attest step. Grouped reads across all the companies. The caller owns authorization:
  every id is read as it is. Raises on a failed read; each surface decides how it degrades."""
  ids = list(dict.fromkeys(str(i) for i in company_ids))
  if not ids:
    return {}

  # Whether an invoice waits for attest does not depend on the förattest or the substitutes, so they are not read.
  policy_rows = await read_rows(
    session,
    """SELECT company_id, enabled, threshold_amount, mode, attesters, preparer_may_attest, two_step_from_sek, updated_by, updated_at,
              NULL AS pre_attesters, NULL AS project_attesters, NULL AS substitutes
         FROM company_attest_policies WHERE company_id = ANY(CAST(:ids AS uuid[])) AND enabled""",
    {"ids": ids},
  )
  policies = {str(row["company_id"]): to_policy(row) for row in policy_rows}
  if not policies:
    return {}

  method_rows = await read_rows(
    session, "SELECT company_id, accounting_method FROM company_settings WHERE company_id = ANY(CAST(:ids AS uuid[]))", {"ids": list(policies)}
  )
  methods: dict[str, str | None] = {str(row["company_id"]): row["accounting_method"] for row in method_rows}
  # Kontantmetoden has no attest step: no queues, as if there were no policy.
  governed = [c for c, policy in policies.items() if company_attests_supplier_invoices(methods.get(c), policy["enabled"])]
  if not governed:
    return {}

  invoices = await _read_owed_invoices(session, governed)

  # What the policy does not hold back could be ready, and may already be at the bank.
  ready_candidates: dict[str, list[str]] = {}
  for invoice in invoices:
    company_id = invoice["company_id"]
    if not payment_waits_for_attest(policies[company_id], methods.get(company_id), invoice):
      ready_candidates.setdefault(company_id, []).append(invoice["id"])
  in_bank_payment = await _read_in_bank_payment(session, ready_candidates)
  shown_elsewhere = await leave_out() if ready_candidates and leave_out else ()

  result: dict[str, AttestQueues] = {c: {"waiting": _empty_queue(), "ready": _empty_queue()} for c in governed}
  for invoice in invoices:
    company_id = invoice["company_id"]
    left_out = invoice["id"] in in_bank_payment or invoice["id"] in shown_elsewhere or bank_entered_holds(invoice, today)
    kind = attest_queue_of(policies[company_id], methods.get(company_id), invoice, left_out)
    if kind is not None:
      _add_to_queue(result[company_id][kind], invoice, today)
  return result


async def _read_owed_invoices(session: AsyncSession, company_ids: Sequence[str]) -> list[dict[str, Any]]:
  """The invoices still owed at `company_ids` that a payment could pay: payable status, not a credit note."""
  rows = await read_rows(
    session,
    """SELECT id, company_id, user_id, status, approved_at, due_date, remaining_amount, auto_debit, bank_entered_at, is_credit_note,
              currency, total, total_sek, exchange_rate
         FROM supplier_invoices
        WHERE company_id = ANY(CAST(:ids AS uuid[])) AND status = ANY(:statuses) AND is_credit_note = false ORDER BY id""",
    {"ids": list(company_ids), "statuses": list(PAYABLE_SUPPLIER_INVOICE_STATUSES)},
  )
  return [invoice_facts(row) for row in rows]


async def _read_in_bank_payment(session: AsyncSession, invoice_ids_by_company: Mapping[str, Sequence[str]]) -> set[str]:
  """Which of the invoices have an open bank payment."""
  in_bank_payment: set[str] = set()
  for read in payment_order_read_chunks(invoice_ids_by_company):
    orders = await read_rows(
      session,
      """SELECT supplier_invoice_id, status, supplier_invoice_payment_id FROM payment_orders
          WHERE company_id = ANY(CAST(:companies AS uuid[])) AND supplier_invoice_id = ANY(CAST(:invoices AS uuid[])) AND status = ANY(:statuses)""",
      {"companies": read["company_ids"], "invoices": read["invoice_ids"], "statuses": list(OPEN_PAYMENT_ORDER_CANDIDATE_STATUSES)},
    )
    in_bank_payment.update(str(order["supplier_invoice_id"]) for order in orders if is_open_payment_order(order))
  return in_bank_payment


async def load_to_pay_queue(session: AsyncSession, company_id: UUID | str, today: str, *, leave_out: LeaveOut | None = None) -> ToPayQueue:
  """The supplier invoices one company has to pay, as the Att göra Betala row counts them: every invoice that waits to be
  paid (waits_to_be_paid), the one population the Att betala tab and status=to_pay read too. Under an attest policy that
  is what its attest does not hold back, the invoices below its threshold included; elsewhere an invoice not attested yet
  waits to be paid as well, as the payment file pays it (crm#1631). Less what another row shows (`leave_out`), so one
  payment is one row. Raises on a failed read, like load_attest_queues."""
  accounting_method = await load_accounting_method(session, company_id)
  policy = await load_attest_policy(session, company_id, today)

  # Before the bank and the other rows are asked: what nothing but the bank could still take out.
  candidates = [
    invoice
    for invoice in await _read_owed_invoices(session, [str(company_id)])
    if waits_to_be_paid(
      invoice,
      at_the_bank=bank_entered_holds(invoice, today),
      waits_for_attest=payment_waits_for_attest(policy, accounting_method, invoice),
    )
  ]
  queue = _empty_queue()
  if not candidates:
    return {"queue": queue}
  in_bank_payment = await _read_in_bank_payment(session, {str(company_id): [c["id"] for c in candidates]})
  shown_elsewhere = await leave_out() if leave_out else ()
  for invoice in candidates:
    if invoice["id"] not in in_bank_payment and invoice["id"] not in shown_elsewhere:
      _add_to_queue(queue, invoice, today)
  return {"queue": queue}
