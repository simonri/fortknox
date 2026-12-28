"""A counterparty that is both customer and supplier, as one relation (port of src/lib/invoices/counterparty-setoff/open-items.ts):
every customer and supplier card of the party, the open customer invoices (what they owe us), the open supplier invoices (what we owe
them), the net per currency and the set-offs between them. Each open invoice says whether it can be set off now, and why not when it
cannot (counterparty_setoff_plan).

Credit notes are left out: they settle their own invoice through the credit flow, never by a set-off, so the net here is the net of
the open invoices, not the whole reskontra balance.
"""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_value
from api.invoices.collections_rows import Row, read_row, read_rows
from api.invoices.counterparty_setoff_plan import OPEN_SUPPLIER_INVOICE_STATUSES, customer_invoice_ineligibility, net_direction, supplier_invoice_ineligibility
from api.invoices.counterparty_setoff_state import (
  MAX_MERGE_HOPS,
  SETOFF_INVOICE_COLUMNS,
  SETOFF_SUPPLIER_INVOICE_COLUMNS,
  open_collection_invoice_ids,
  payment_in_flight_supplier_invoice_ids,
  resolve_canonical_parties,
  to_setoff_invoice_facts,
  to_setoff_supplier_invoice_facts,
  uuid_list,
)
from api.invoices.overdue import OWED_INVOICES_SQL
from api.money import round_ore

OPEN_ITEM_LIMIT = 500
"""Rows read per side: a counterparty with more open invoices than this is not a set-off case."""
_SETOFF_HISTORY_LIMIT = 50


async def _canonical_party_for(
  session: AsyncSession, company_id: str, party_id: UUID | str | None, customer_id: UUID | str | None, supplier_id: UUID | str | None
) -> str | None:
  """The canonical party a reference points at, or None when it has none."""
  if party_id is not None:
    found: str | None = str(party_id)
  else:
    table, card_id = ("customers", customer_id) if customer_id is not None else ("suppliers", supplier_id)
    card = await read_row(
      session, f"SELECT party_id FROM {table} WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)", c=company_id, id=str(card_id)
    )
    found = card["party_id"] if card else None
  if not found:
    return None
  return (await resolve_canonical_parties(session, company_id, [found])).get(found)


async def _member_party_ids(session: AsyncSession, company_id: str, canonical_id: str) -> list[str]:
  """The party and every party merged into it, directly or through another merge: the ids a card of this counterparty can point at."""
  members = [canonical_id]
  frontier = [canonical_id]
  for _ in range(MAX_MERGE_HOPS):
    if not frontier:
      break
    merged = await read_rows(
      session, "SELECT id FROM parties WHERE company_id = CAST(:c AS uuid) AND merged_into = ANY(:ids)", c=company_id, ids=uuid_list(frontier)
    )
    frontier = [row["id"] for row in merged if row["id"] not in members]
    members += frontier
  return members


def _totals_by_currency(receivables: Sequence[Row], payables: Sequence[Row]) -> list[Row]:
  sums: dict[str, dict[str, Decimal]] = {}
  for side, items in (("receivable", receivables), ("payable", payables)):
    for item in items:
      sums.setdefault(item["currency"], {"receivable": Decimal(0), "payable": Decimal(0)})[side] += item["remaining_amount"]
  totals: list[Row] = []
  for currency in sorted(sums):
    receivable, payable = round_ore(sums[currency]["receivable"]), round_ore(sums[currency]["payable"])
    net = round_ore(receivable - payable)
    totals.append({"currency": currency, "receivable": receivable, "payable": payable, "net": net, "direction": net_direction(net)})
  return totals


async def _receivables(session: AsyncSession, company_id: str, party_id: str, customers: Sequence[Row]) -> list[Row]:
  if not customers:
    return []
  rows = await read_rows(
    session,
    f"""
    SELECT {SETOFF_INVOICE_COLUMNS} FROM invoices i
     WHERE company_id = CAST(:c AS uuid) AND customer_id = ANY(:ids) AND {OWED_INVOICES_SQL}
     ORDER BY invoice_date LIMIT :limit
    """,
    c=company_id,
    ids=uuid_list(card["id"] for card in customers),
    limit=OPEN_ITEM_LIMIT,
  )
  collections = await open_collection_invoice_ids(session, company_id, [row["id"] for row in rows])
  receivables: list[Row] = []
  for row in rows:
    facts = to_setoff_invoice_facts(row, party_id=party_id, collection_open=row["id"] in collections)
    reason = customer_invoice_ineligibility(facts)
    receivables.append(
      {
        "invoice_id": row["id"],
        "customer_id": row["customer_id"],
        "number": facts.number,
        "invoice_date": row["invoice_date"],
        "due_date": row["due_date"],
        "currency": row["currency"] if row["currency"] is not None else "SEK",
        "total": facts.total,
        "remaining_amount": round_ore(facts.remaining),
        "status": row["status"],
        "setoff_eligible": reason is None,
        "ineligible_reason": reason,
      }
    )
  return receivables


async def _payables(session: AsyncSession, company_id: str, party_id: str, suppliers: Sequence[Row]) -> list[Row]:
  if not suppliers:
    return []
  rows = await read_rows(
    session,
    f"""
    SELECT {SETOFF_SUPPLIER_INVOICE_COLUMNS} FROM supplier_invoices i
     WHERE company_id = CAST(:c AS uuid) AND supplier_id = ANY(:ids) AND is_credit_note = false AND status = ANY(:open) AND remaining_amount > 0
     ORDER BY invoice_date LIMIT :limit
    """,
    c=company_id,
    ids=uuid_list(card["id"] for card in suppliers),
    open=list(OPEN_SUPPLIER_INVOICE_STATUSES),
    limit=OPEN_ITEM_LIMIT,
  )
  in_flight = await payment_in_flight_supplier_invoice_ids(session, company_id, rows)
  payables: list[Row] = []
  for row in rows:
    facts = to_setoff_supplier_invoice_facts(row, party_id=party_id, payment_in_flight=row["id"] in in_flight)
    reason = supplier_invoice_ineligibility(facts)
    payables.append(
      {
        "supplier_invoice_id": row["id"],
        "supplier_id": row["supplier_id"],
        "number": row["supplier_invoice_number"],
        "arrival_number": row["arrival_number"],
        "invoice_date": row["invoice_date"],
        "due_date": row["due_date"],
        "currency": row["currency"] if row["currency"] is not None else "SEK",
        "total": facts.total,
        "remaining_amount": round_ore(facts.remaining),
        "status": row["status"],
        "setoff_eligible": reason is None,
        "ineligible_reason": reason,
      }
    )
  return payables


async def load_counterparty_balance(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  party_id: UUID | str | None = None,
  customer_id: UUID | str | None = None,
  supplier_id: UUID | str | None = None,
) -> dict[str, Any] | None:
  """loadCounterpartyBalance: one counterparty (named by exactly one of the ids) as its CounterpartyBalance JSON `{party, customers,
  suppliers, receivables, payables, totals, setoffs}`, or None when the reference has no party (a card without an org number that was
  never linked to one)."""
  company = str(company_id)
  canonical_id = await _canonical_party_for(session, company, party_id, customer_id, supplier_id)
  if canonical_id is None:
    return None
  party = await read_row(
    session,
    "SELECT id, display_name, legal_name, org_number FROM parties WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
    c=company,
    id=canonical_id,
  )
  if party is None:
    return None
  members = uuid_list(await _member_party_ids(session, company, canonical_id))
  customers, suppliers = [
    await read_rows(
      session, f"SELECT id, name FROM {table} WHERE company_id = CAST(:c AS uuid) AND party_id = ANY(:ids) ORDER BY created_at", c=company, ids=members
    )
    for table in ("customers", "suppliers")
  ]
  setoffs = await read_rows(
    session,
    """
    SELECT id AS setoff_id, setoff_date, amount, status, invoice_id, supplier_invoice_id, journal_entry_id, note FROM counterparty_setoffs
     WHERE company_id = CAST(:c AS uuid) AND party_id = ANY(:ids) ORDER BY setoff_date DESC, created_at DESC LIMIT :limit
    """,
    c=company,
    ids=members,
    limit=_SETOFF_HISTORY_LIMIT,
  )
  receivables = await _receivables(session, company, canonical_id, customers)
  payables = await _payables(session, company, canonical_id, suppliers)
  return pg_value(
    {
      "party": {
        "party_id": party["id"],
        "name": party["legal_name"] if party["legal_name"] is not None else party["display_name"],
        "org_number": party["org_number"],
      },
      "customers": [{"customer_id": card["id"], "name": card["name"]} for card in customers],
      "suppliers": [{"supplier_id": card["id"], "name": card["name"]} for card in suppliers],
      "receivables": receivables,
      "payables": payables,
      "totals": _totals_by_currency(receivables, payables),
      "setoffs": setoffs,
    }
  )
