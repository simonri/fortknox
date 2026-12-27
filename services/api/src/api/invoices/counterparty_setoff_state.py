"""What the set-off reads (port of src/lib/invoices/counterparty-setoff/state.ts, ported early by invoicing.api.22): invoices and
supplier invoices as SetoffInvoiceFacts and SetoffSupplierInvoiceFacts, with their customer's and supplier's canonical party, an open
collection case on the claim and a payment the bank may still carry out on the debt.

Reads the parties table directly (merged_into) rather than api.parties, as the TS, so invoicing takes no edge to it here. The TS asked
by id in slices of 100 for the gateway's URL limit; one query takes them all.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.ledger_carried_sek import carried_sek_of
from api.currency.currency_utils import is_ledger_currency
from api.invoices.collections_rows import Row, read_row, read_rows
from api.invoices.counterparty_setoff_errors import SetoffErrorCode
from api.invoices.counterparty_setoff_plan import SetoffInvoiceFacts, SetoffSupplierInvoiceFacts
from api.transactions.payments.order_status import OPEN_PAYMENT_ORDER_CANDIDATE_STATUSES, is_open_payment_order

SETOFF_INVOICE_COLUMNS = """i.id, i.invoice_number, i.external_invoice_number, i.status, i.document_type, i.credited_invoice_id, i.currency, i.total,
  i.remaining_amount, i.paid_amount, i.deduction_total, i.invoice_date, i.due_date, i.journal_entry_id, i.customer_id"""
SETOFF_SUPPLIER_INVOICE_COLUMNS = """i.id, i.supplier_invoice_number, i.arrival_number, i.status, i.is_credit_note, i.currency, i.total,
  i.remaining_amount, i.paid_amount, i.invoice_date, i.due_date, i.registration_journal_entry_id, i.bank_entered_at, i.supplier_id"""

MAX_MERGE_HOPS = 16
"""The longest merged_into chain followed, as canonical_party_id does."""


def uuid_list(ids: Iterable[UUID | str]) -> list[UUID]:
  return [UUID(str(id_)) for id_ in ids]


async def resolve_canonical_parties(session: AsyncSession, company_id: UUID | str, party_ids: Sequence[str]) -> Mapping[str, str]:
  """resolveCanonicalParties: each party id's canonical party, merged_into followed to the surviving party. Ids that are not the
  company's parties are left out."""
  merged_into: dict[str, str | None] = {}
  asked = list(dict.fromkeys(party_ids))
  pending = asked
  for _ in range(MAX_MERGE_HOPS):
    if not pending:
      break
    found = await read_rows(
      session, "SELECT id, merged_into FROM parties WHERE company_id = CAST(:c AS uuid) AND id = ANY(:ids)", c=str(company_id), ids=uuid_list(pending)
    )
    merged_into.update({row["id"]: row["merged_into"] for row in found})
    pending = list(dict.fromkeys(row["merged_into"] for row in found if row["merged_into"] and row["merged_into"] not in merged_into))
  canonical: dict[str, str] = {}
  for id_ in asked:
    if id_ not in merged_into:
      continue
    current = id_
    for _ in range(MAX_MERGE_HOPS):
      next_ = merged_into.get(current)
      if not next_ or next_ not in merged_into:
        break
      current = next_
    canonical[id_] = current
  return canonical


async def open_collection_invoice_ids(session: AsyncSession, company_id: UUID | str, invoice_ids: Sequence[str]) -> set[str]:
  """openCollectionInvoiceIds: the invoices among `invoice_ids` with an open collection case."""
  if not invoice_ids:
    return set()
  found = await read_rows(
    session,
    "SELECT invoice_id FROM collection_cases WHERE company_id = CAST(:c AS uuid) AND is_open AND invoice_id = ANY(:ids)",
    c=str(company_id),
    ids=uuid_list(invoice_ids),
  )
  return {row["invoice_id"] for row in found}


async def payment_in_flight_supplier_invoice_ids(session: AsyncSession, company_id: UUID | str, rows: Sequence[Mapping[str, Any]]) -> set[str]:
  """paymentInFlightSupplierInvoiceIds: the supplier invoices among `rows` ({id, bank_entered_at}) the bank may still pay in full:
  entered at the bank, in a payment file that is not cancelled, or in an open payment order. A set-off on top would pay the debt
  twice."""
  in_flight = {row["id"] for row in rows if row["bank_entered_at"]}
  if not rows:
    return in_flight
  company, ids = str(company_id), uuid_list(row["id"] for row in rows)
  orders = await read_rows(
    session,
    """
    SELECT supplier_invoice_id, status, supplier_invoice_payment_id FROM payment_orders
     WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = ANY(:ids) AND status = ANY(:open) AND supplier_invoice_payment_id IS NULL
    """,
    c=company,
    ids=ids,
    open=list(OPEN_PAYMENT_ORDER_CANDIDATE_STATUSES),
  )
  in_flight |= {order["supplier_invoice_id"] for order in orders if is_open_payment_order(order)}
  batch_items = await read_rows(
    session,
    """
    SELECT bi.supplier_invoice_id FROM supplier_payment_batch_items bi
      JOIN supplier_payment_batches b ON b.id = bi.batch_id
     WHERE bi.company_id = CAST(:c AS uuid) AND bi.supplier_invoice_id = ANY(:ids) AND b.status = 'created'
    """,
    c=company,
    ids=ids,
  )
  return in_flight | {item["supplier_invoice_id"] for item in batch_items}


def _num(value: Decimal | None) -> Decimal:
  return Decimal(0) if value is None else value


def _remaining(row: Mapping[str, Any]) -> Decimal:
  return _num(row["total"]) if row["remaining_amount"] is None else row["remaining_amount"]


def to_setoff_invoice_facts(row: Mapping[str, Any], *, party_id: str | None, collection_open: bool, carried_sek: Decimal | None = None) -> SetoffInvoiceFacts:
  return SetoffInvoiceFacts(
    id=row["id"],
    number=row["invoice_number"] if row["invoice_number"] is not None else row["external_invoice_number"],
    status=row["status"],
    document_type=row["document_type"],
    credited_invoice_id=row["credited_invoice_id"],
    currency=row["currency"],
    total=_num(row["total"]),
    remaining=_remaining(row),
    paid=_num(row["paid_amount"]),
    deduction_total=_num(row["deduction_total"]),
    invoice_date=row["invoice_date"],
    due_date=row["due_date"],
    booked=bool(row["journal_entry_id"]),
    carried_sek=carried_sek,
    party_id=party_id,
    collection_open=collection_open,
  )


def to_setoff_supplier_invoice_facts(row: Mapping[str, Any], *, party_id: str | None, payment_in_flight: bool) -> SetoffSupplierInvoiceFacts:
  return SetoffSupplierInvoiceFacts(
    id=row["id"],
    number=row["supplier_invoice_number"],
    arrival_number=row["arrival_number"],
    status=row["status"],
    is_credit_note=row["is_credit_note"] is True,
    currency=row["currency"],
    total=_num(row["total"]),
    remaining=_remaining(row),
    paid=_num(row["paid_amount"]),
    invoice_date=row["invoice_date"],
    due_date=row["due_date"],
    booked=bool(row["registration_journal_entry_id"]),
    party_id=party_id,
    payment_in_flight=payment_in_flight,
  )


@dataclass(frozen=True, slots=True)
class SetoffPairState:
  invoice: SetoffInvoiceFacts
  supplier_invoice: SetoffSupplierInvoiceFacts
  customer_name: str | None
  supplier_name: str | None


async def _carried_sek(session: AsyncSession, company_id: UUID | str, invoice: Row) -> Decimal | None:
  """What 151x carries when the issue verifikat booked the öresavrundning; None (and no read) for every other invoice. A set-off is
  SEK only."""
  if not is_ledger_currency(invoice["currency"]):
    return None
  # The remainder the planner uses and the SQL reads.
  document = {key: invoice[key] for key in ("id", "currency", "journal_entry_id")}
  document |= {"remaining_amount": _remaining(invoice), "total": _num(invoice["total"]), "paid_amount": _num(invoice["paid_amount"])}
  return await carried_sek_of(session, company_id, "customer", document)


async def load_setoff_pair(session: AsyncSession, company_id: UUID | str, invoice_id: str, supplier_invoice_id: str) -> SetoffPairState | SetoffErrorCode:
  """loadSetoffPair: the pair a set-off would settle, as the planner reads it, or the code of the invoice that is missing."""
  company = str(company_id)
  invoice = await read_row(
    session,
    f"""
    SELECT {SETOFF_INVOICE_COLUMNS}, p.name AS party_name, p.party_id FROM invoices i
      LEFT JOIN customers p ON p.id = i.customer_id AND p.company_id = i.company_id
     WHERE i.company_id = CAST(:c AS uuid) AND i.id = CAST(:i AS uuid)
    """,
    c=company,
    i=str(invoice_id),
  )
  if invoice is None:
    return "SETOFF_INVOICE_NOT_FOUND"
  supplier_invoice = await read_row(
    session,
    f"""
    SELECT {SETOFF_SUPPLIER_INVOICE_COLUMNS}, p.name AS party_name, p.party_id FROM supplier_invoices i
      LEFT JOIN suppliers p ON p.id = i.supplier_id AND p.company_id = i.company_id
     WHERE i.company_id = CAST(:c AS uuid) AND i.id = CAST(:i AS uuid)
    """,
    c=company,
    i=str(supplier_invoice_id),
  )
  if supplier_invoice is None:
    return "SETOFF_SUPPLIER_INVOICE_NOT_FOUND"

  canonical = await resolve_canonical_parties(session, company, [id_ for id_ in (invoice["party_id"], supplier_invoice["party_id"]) if id_])
  collections = await open_collection_invoice_ids(session, company, [invoice["id"]])
  in_flight = await payment_in_flight_supplier_invoice_ids(session, company, [supplier_invoice])
  return SetoffPairState(
    invoice=to_setoff_invoice_facts(
      invoice,
      party_id=canonical.get(invoice["party_id"]),
      collection_open=invoice["id"] in collections,
      carried_sek=await _carried_sek(session, company, invoice),
    ),
    supplier_invoice=to_setoff_supplier_invoice_facts(
      supplier_invoice, party_id=canonical.get(supplier_invoice["party_id"]), payment_in_flight=supplier_invoice["id"] in in_flight
    ),
    customer_name=invoice["party_name"],
    supplier_name=supplier_invoice["party_name"],
  )


async def count_pair_setoffs(session: AsyncSession, company_id: UUID | str, invoice_id: str, supplier_invoice_id: str) -> int:
  """countPairSetoffs: how many set-offs the pair already has, reversed ones included (the next id's ordinal)."""
  row = await read_row(
    session,
    """
    SELECT count(*) AS n FROM counterparty_setoffs
     WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND supplier_invoice_id = CAST(:s AS uuid)
    """,
    c=str(company_id),
    i=str(invoice_id),
    s=str(supplier_invoice_id),
  )
  return row["n"] if row else 0
