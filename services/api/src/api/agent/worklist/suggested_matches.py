"""Bank rows with the invoice, begäran or person they look paid by, one click from booked (the SuggestedMatch lists of
src/lib/worklist/categories.ts).

Hints on the row (potential_*_id) are write-once: nothing revisits them when the invoice is settled by another bank row, so the candidates
are checked here, at read time. The other pairings have no hint and are computed from what is open. Each list answers nothing, with a
logged error, when a read of it fails."""

from collections.abc import Collection, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.worklist.due import list_expense_payouts_due
from api.agent.worklist.failed_reads import error_reason, log, read_rows
from api.agent.worklist.types import SuggestedMatch
from api.expenses.payout_candidates import match_transactions_to_expense_payouts
from api.invoices.matchable_statuses import MATCHABLE_INVOICE_STATUSES, MATCHABLE_SUPPLIER_INVOICE_STATUSES
from api.invoices.overdue import OWED_INVOICES_SQL
from api.invoices.rot_rut_payout_candidates import load_open_rot_rut_payout_requests
from api.invoices.rot_rut_payout_matching import OPEN_ROT_RUT_PAYOUT_STATUSES, expected_rot_rut_payout_amount, is_matchable_rot_rut_payout_request
from api.invoices.rot_rut_payout_set_matching import match_transactions_to_rot_rut_payout_sets
from api.money import round_ore
from api.transactions.invoice_combination import CombinationInvoice, CombinationRow, match_rows_to_invoice_combinations
from api.transactions.part_suggestions import BANKGIRO_SPLIT_METHOD

type Row = dict[str, Any]

SUGGESTED_MATCH_SCAN_CAP: Final = 200
"""How many hinted rows countSuggestedMatches reads."""

# The newest unbooked rows scanned for a bundled ROT/RUT payout and for a payment of several invoices.
_ROT_RUT_SET_SCAN_LIMIT: Final = 200
_INVOICE_COMBINATION_SCAN_LIMIT: Final = 200

# Open invoices read per direction for the combination search. A read that comes back full may be missing the invoice that makes a second
# set fit, so that direction proposes nothing: a set is only offered when it is the one explanation.
_INVOICE_COMBINATION_POOL_LIMIT: Final = 500


async def _read(session: AsyncSession, label: str, company_id: UUID | str, sql: str, **params: Any) -> list[Row] | None:
  """The rows, the company bound as :c; None, logged with the company, when they cannot be read."""
  try:
    async with session.begin_nested():
      return await read_rows(session, sql, c=str(company_id), **params)
  except Exception as error:
    log.error(f"worklist {label}", {"companyId": str(company_id), **error_reason(error)})
    return None


def _suggestion(tx: Mapping[str, Any], kind: str, candidate_id: str, number: str | None, counterparty: str | None, total: Any, **extra: Any) -> SuggestedMatch:
  return {
    "transaction_id": tx["id"],
    "transaction_date": tx["date"],
    "transaction_description": tx["description"] or "",
    "transaction_amount": tx["amount"],
    "transaction_currency": tx["currency"] or "SEK",
    "kind": kind,
    "candidate_id": candidate_id,
    "candidate_number": number,
    "counterparty_name": counterparty,
    "candidate_total": total,
    **extra,
  }


# The candidate joins are the check of the hint: one settled elsewhere, deleted or another company's joins nothing, and the row is dropped
# rather than shown with a confirm the endpoint can only refuse.
_HINTED_ROWS = """
  SELECT t.id, t.date, t.description, t.amount, t.currency,
         i.id AS invoice_id, i.invoice_number, i.total AS invoice_total, c.name AS customer_name,
         s.id AS supplier_invoice_id, s.supplier_invoice_number, s.total AS supplier_invoice_total, sup.name AS supplier_name,
         p.id AS payout_id, p.name AS payout_name, COALESCE(p.decided_total, p.requested_total) AS payout_total
    FROM transactions t
    LEFT JOIN invoices i ON i.id = t.potential_invoice_id AND i.company_id = t.company_id
         AND i.status = ANY(:invoice_statuses) AND i.remaining_amount > 0
    LEFT JOIN customers c ON c.id = i.customer_id
    LEFT JOIN supplier_invoices s ON s.id = t.potential_supplier_invoice_id AND s.company_id = t.company_id
         AND s.status = ANY(:supplier_statuses) AND s.remaining_amount > 0
    LEFT JOIN suppliers sup ON sup.id = s.supplier_id
    LEFT JOIN rot_rut_payout_requests p ON p.id = t.potential_rot_rut_payout_request_id AND p.company_id = t.company_id
         AND p.status = ANY(:payout_statuses) AND p.settlement_journal_entry_id IS NULL
   WHERE t.company_id = CAST(:c AS uuid) AND t.is_business IS NULL AND NOT t.is_ignored
     AND (t.potential_invoice_id IS NOT NULL OR t.potential_supplier_invoice_id IS NOT NULL OR t.potential_rot_rut_payout_request_id IS NOT NULL)
   ORDER BY t.date DESC LIMIT :limit
"""


def _hinted(tx: Mapping[str, Any]) -> SuggestedMatch | None:
  # An invoice wins over a supplier invoice when both are hinted, as on the transactions page.
  if tx["invoice_id"]:
    return _suggestion(tx, "invoice", tx["invoice_id"], tx["invoice_number"], tx["customer_name"], tx["invoice_total"])
  if tx["supplier_invoice_id"]:
    return _suggestion(tx, "supplier_invoice", tx["supplier_invoice_id"], tx["supplier_invoice_number"], tx["supplier_name"], tx["supplier_invoice_total"])
  if tx["payout_id"]:
    return _suggestion(tx, "rot_rut_payout", tx["payout_id"], tx["payout_name"], "Skatteverket", tx["payout_total"])
  return None


async def list_suggested_matches(session: AsyncSession, company_id: UUID | str, limit: int = 20) -> list[SuggestedMatch]:
  """listSuggestedMatches: SuggestedMatch rows, the matches one click confirms. The hinted rows first, then utlägg payouts, bundled ROT/RUT
  payouts and payments of several invoices; a row keeps its first suggestion, and an invoice a hint is about to settle is offered to no
  set."""
  hinted = await _read(
    session,
    "listSuggestedMatches failed",
    company_id,
    _HINTED_ROWS,
    invoice_statuses=list(MATCHABLE_INVOICE_STATUSES),
    supplier_statuses=list(MATCHABLE_SUPPLIER_INVOICE_STATUSES),
    payout_statuses=list(OPEN_ROT_RUT_PAYOUT_STATUSES),
    limit=limit,
  )
  if hinted is None:
    return []
  matches = [match for match in map(_hinted, hinted) if match]
  for computed in (
    await list_expense_payout_suggestions(session, company_id, limit),
    await list_rot_rut_payout_set_suggestions(session, company_id, limit),
  ):
    seen = {match["transaction_id"] for match in matches}
    matches += [match for match in computed if match["transaction_id"] not in seen]
  return matches + await list_invoice_combination_suggestions(
    session,
    company_id,
    limit,
    taken_transactions={match["transaction_id"] for match in matches},
    taken_invoices={match["candidate_id"] for match in matches if match["kind"] in ("invoice", "supplier_invoice")},
  )


async def list_expense_payout_suggestions(session: AsyncSession, company_id: UUID | str, limit: int = 20) -> list[SuggestedMatch]:
  """listExpensePayoutSuggestions: the unbooked SEK outflows that equal one person's unpaid utlägg to the öre."""
  people = await list_expense_payouts_due(session, company_id)
  if not people:
    return []
  txs = await _read(
    session,
    "listExpensePayoutSuggestions failed",
    company_id,
    """SELECT id, date, description, amount, currency, is_business, journal_entry_id FROM transactions
        WHERE company_id = CAST(:c AS uuid) AND is_business IS NULL AND NOT is_ignored AND amount = ANY(CAST(:amounts AS numeric[]))
        ORDER BY date DESC LIMIT :limit""",
    amounts=[-round_ore(person["total_sek"]) for person in people],
    limit=limit,
  )
  paired = match_transactions_to_expense_payouts(txs or [], people)
  out: list[SuggestedMatch] = []
  for tx in txs or []:
    if tx["id"] in paired:
      person = paired[tx["id"]]["person"]
      out.append(_suggestion(tx, "expense_payout", person["key"], None, person["claimant_name"], person["total_sek"], claim_ids=person["claim_ids"]))
  return out


async def list_rot_rut_payout_set_suggestions(session: AsyncSession, company_id: UUID | str, limit: int = 20) -> list[SuggestedMatch]:
  """listRotRutPayoutSetSuggestions: the unbooked SEK income rows that equal the sum of several open begäran, which Skatteverket pays in one
  transfer. Nothing for a company with fewer than two open begäran; a row that equals one begäran is the hint's job."""
  pool = [request for request in await load_open_rot_rut_payout_requests(session, company_id) if is_matchable_rot_rut_payout_request(request)]
  if len(pool) < 2:
    return []
  expected = [expected_rot_rut_payout_amount(request) for request in pool]
  # A row with an invoice hint is no candidate. One hinted at a begäran is read: the matcher skips it, and takes its begäran out of the pool.
  txs = await _read(
    session,
    "listRotRutPayoutSetSuggestions failed",
    company_id,
    """SELECT id, date, description, merchant_name, amount, currency, is_business, journal_entry_id, potential_rot_rut_payout_request_id
         FROM transactions
        WHERE company_id = CAST(:c AS uuid) AND is_business IS NULL AND NOT is_ignored AND journal_entry_id IS NULL
          AND potential_invoice_id IS NULL AND amount BETWEEN :smallest AND :all_of_them
        ORDER BY date DESC LIMIT :scan""",
    smallest=min(expected),
    all_of_them=round_ore(sum(expected, Decimal(0))),
    scan=_ROT_RUT_SET_SCAN_LIMIT,
  )
  paired = match_transactions_to_rot_rut_payout_sets(txs or [], pool)
  out: list[SuggestedMatch] = []
  for tx in txs or []:
    match = paired.get(tx["id"])
    if match and len(match["requests"]) > 1:
      requests = match["requests"]
      names = " + ".join(request["name"] for request in requests)
      ids = [request["id"] for request in requests]
      out.append(_suggestion(tx, "rot_rut_payout", ids[0], names, "Skatteverket", match["total"], request_ids=ids))
  return out[:limit]


@dataclass(frozen=True, kw_only=True)
class _PoolInvoice(CombinationInvoice):
  number: str | None
  counterparty_name: str | None
  status: str


_OPEN_CUSTOMER_INVOICES = f"""
  SELECT id, customer_id AS counterparty_id, (SELECT name FROM customers WHERE id = invoices.customer_id) AS counterparty_name,
         invoice_number AS number, remaining_amount AS remaining, currency, invoice_date, due_date, status
    FROM invoices WHERE company_id = CAST(:c AS uuid) AND {OWED_INVOICES_SQL} LIMIT :pool
"""

# LF-<arrival number> is the batch dialog's label for an invoice without the supplier's number.
_OPEN_SUPPLIER_INVOICES = """
  SELECT id, supplier_id AS counterparty_id, (SELECT name FROM suppliers WHERE id = supplier_invoices.supplier_id) AS counterparty_name,
         COALESCE(supplier_invoice_number, 'LF-' || arrival_number) AS number, remaining_amount AS remaining, currency, invoice_date, due_date, status
    FROM supplier_invoices
   WHERE company_id = CAST(:c AS uuid) AND NOT is_credit_note AND status = ANY(:statuses) AND remaining_amount > 0 LIMIT :pool
"""


def _pool(rows: Sequence[Mapping[str, Any]], taken: Collection[str]) -> list[_PoolInvoice]:
  """The invoices a set may hold: none when the read came back full, or when no counterparty has two."""
  if len(rows) >= _INVOICE_COMBINATION_POOL_LIMIT:
    return []
  pool = [_PoolInvoice(**row) for row in rows if row["id"] not in taken]
  counterparties = [invoice.counterparty_id for invoice in pool if invoice.counterparty_id]
  return pool if len(set(counterparties)) < len(counterparties) else []


async def list_invoice_combination_suggestions(
  session: AsyncSession,
  company_id: UUID | str,
  limit: int = 20,
  *,
  taken_transactions: AbstractSet[str] = frozenset(),
  taken_invoices: AbstractSet[str] = frozenset(),
) -> list[Row]:
  """listInvoiceCombinationSuggestions: the unbooked SEK rows that settle several open invoices of one counterparty to the öre; the rule is
  api.transactions.invoice_combination. Confirmed in the batch allocation (`allocations`), so the pools are the invoices its dialog offers.
  `taken_*` are the rows another suggestion covers and the invoices a hint is about to settle."""
  failed = "listInvoiceCombinationSuggestions failed"
  customer_rows = await _read(session, failed, company_id, _OPEN_CUSTOMER_INVOICES, pool=_INVOICE_COMBINATION_POOL_LIMIT)
  supplier_rows = await _read(
    session, failed, company_id, _OPEN_SUPPLIER_INVOICES, statuses=list(MATCHABLE_SUPPLIER_INVOICE_STATUSES), pool=_INVOICE_COMBINATION_POOL_LIMIT
  )
  if customer_rows is None or supplier_rows is None:
    return []
  customer, supplier = _pool(customer_rows, taken_invoices), _pool(supplier_rows, taken_invoices)
  if not customer and not supplier:
    return []

  scanned = await _read(
    session,
    failed,
    company_id,
    """SELECT id, date, description, amount, currency, potential_match_method FROM transactions
        WHERE company_id = CAST(:c AS uuid) AND is_business IS NULL AND NOT is_ignored AND journal_entry_id IS NULL
          AND ((:receipts AND amount > 0) OR (:payments AND amount < 0))
        ORDER BY date DESC LIMIT :scan""",
    receipts=bool(customer),
    payments=bool(supplier),
    scan=_INVOICE_COMBINATION_SCAN_LIMIT,
  )
  # A Bankgirot split has an allocation of its own, part by part.
  txs = [tx for tx in scanned or [] if tx["id"] not in taken_transactions and tx["potential_match_method"] != BANKGIRO_SPLIT_METHOD]
  paired = match_rows_to_invoice_combinations(
    [CombinationRow(id=tx["id"], amount=tx["amount"], currency=tx["currency"], date=tx["date"]) for tx in txs], customer=customer, supplier=supplier
  )
  if not paired:
    return []

  # The dialog's guard: an invoice whose status still says unpaid but that has a payment voucher is not offered.
  paid = await _read(
    session,
    failed,
    company_id,
    """SELECT invoice_id AS id FROM invoice_payments
        WHERE company_id = CAST(:c AS uuid) AND invoice_id = ANY(CAST(:ids AS uuid[])) AND journal_entry_id IS NOT NULL
       UNION
       SELECT supplier_invoice_id FROM supplier_invoice_payments
        WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = ANY(CAST(:ids AS uuid[])) AND journal_entry_id IS NOT NULL""",
    ids=[invoice.id for match in paired.values() for invoice in match.invoices if invoice.status != "partially_paid"],
  )
  if paid is None:
    return []
  settled = {row["id"] for row in paid}

  out: list[SuggestedMatch] = []
  for tx in txs:
    match = paired.get(tx["id"])
    if match is None or any(invoice.id in settled for invoice in match.invoices):
      continue
    receipt = tx["amount"] > 0
    kind, id_key = ("customer_invoice", "invoice_id") if receipt else ("supplier_invoice", "supplier_invoice_id")
    numbers = [invoice.number for invoice in match.invoices if invoice.number]
    first = match.invoices[0]
    out.append(
      _suggestion(
        tx,
        "invoice" if receipt else "supplier_invoice",
        first.id,
        " + ".join(numbers) or None,
        first.counterparty_name,
        match.total,
        allocations=[{"kind": kind, id_key: invoice.id, "amount": round_ore(invoice.remaining)} for invoice in match.invoices],
      )
    )
  return out[:limit]
