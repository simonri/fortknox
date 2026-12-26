"""Port of src/lib/collections/settlements.ts: payouts of the collections provider booked in the ledger. Rows and answers are
mappings with the columns' names and the TypeScript's keys.

Ported so far (invoicing.api.19 part 2, for the payouts page): reading a payout with its lines, the voucher booked by hand it may
duplicate, and the voucher its booking would post. The booking itself and the sync are stubs (PLAN 4.10) until part 3.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso
from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.invoices.collections_catalogue import get_collections_provider
from api.invoices.collections_port import CollectionsRoute
from api.invoices.collections_rows import Row, read_row, read_rows
from api.invoices.collections_service_deps import load_connection_by_id
from api.invoices.collections_settlement_posting import (
  ChosenAccounts,
  CollectedCapitalInput,
  SettlementLineInput,
  SettlementPlan,
  SettlementPlanInput,
  plan_settlement_voucher,
)
from api.money import round_ore

SETTLEMENT_VAT_INVOICE_ACCEPTED = False
"""Whether the ledger accepts the provider's settlement as a valid VAT invoice for the fees it withholds. Off until the accountant has
seen a Swedish sample settlement: until then the VAT on the provider's fees always waits for a person (2641 or 6062), whatever the
catalogue's settlementIsVatInvoice says. Turning it on is a reviewed code change, not a setting."""

SETTLEMENT_DUPLICATE_WINDOW_DAYS = 5
"""The duplicate guard looks for a hand-booked payout this many days either side of the payout day."""

SETTLEMENT_IGNORED_REASON_MAX = 500


async def load_settlement(session: AsyncSession, company_id: Any, settlement_id: str) -> Row | None:
  return await read_row(
    session,
    "SELECT * FROM collection_settlements WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)",
    c=str(company_id),
    i=settlement_id,
  )


async def load_settlement_lines(session: AsyncSession, company_id: Any, settlement_id: str) -> list[Row]:
  return await read_rows(
    session,
    "SELECT * FROM collection_settlement_lines WHERE company_id = CAST(:c AS uuid) AND settlement_id = CAST(:i AS uuid) ORDER BY position",
    c=str(company_id),
    i=settlement_id,
  )


async def _newest_case_by_invoice(session: AsyncSession, company_id: str, invoice_ids: Sequence[str]) -> dict[str, str]:
  """loadCaseIndex's byInvoice: the newest reachable case of each invoice."""
  if not invoice_ids:
    return {}
  rows = await read_rows(
    session,
    """
    SELECT id, invoice_id FROM collection_cases
     WHERE company_id = CAST(:c AS uuid) AND invoice_id = ANY(CAST(:ids AS uuid[])) AND submission_status IN ('submitted', 'registered')
     ORDER BY created_at
    """,
    c=company_id,
    ids=list(invoice_ids),
  )
  return {row["invoice_id"]: row["id"] for row in rows}


async def _line_case_ids(session: AsyncSession, company_id: str, lines: Sequence[Row]) -> dict[int, list[str]]:
  """The cases each line belongs to: its own, or (merged cases) one per original invoice; empty when any is unknown."""
  originals = list(dict.fromkeys(i for line in lines if not line["case_id"] for i in line["original_invoice_ids"]))
  by_invoice = await _newest_case_by_invoice(session, company_id, originals)
  result: dict[int, list[str]] = {}
  for line in lines:
    if line["case_id"]:
      result[line["position"]] = [line["case_id"]]
      continue
    cases = [by_invoice[i] for i in line["original_invoice_ids"] if i in by_invoice]
    result[line["position"]] = cases if len(cases) == len(line["original_invoice_ids"]) else []
  return result


async def _company_vat_registered(session: AsyncSession, company_id: str) -> bool:
  """Whether a VAT-registered company (a missing settings row or value counts as registered)."""
  row = await read_row(session, "SELECT vat_registered FROM company_settings WHERE company_id = CAST(:c AS uuid)", c=company_id)
  return row is None or row["vat_registered"] is not False


async def _vat_invoice_accepted(route: CollectionsRoute, accepted: bool | None) -> bool:
  if accepted is not None:
    return accepted
  if not SETTLEMENT_VAT_INVOICE_ACCEPTED:
    return False
  provider = await get_collections_provider(route)
  return provider is not None and provider["features"]["settlementIsVatInvoice"] is True


async def _payout_bank_text(session: AsyncSession, settlement: Row) -> str | None:
  """What the payout's bank row says, to tell it from other bank rows of the same amount: the payout's bank reference when the
  provider sends one (a KID, Norwegian payouts), else the first word of the provider's name, which a payout without a reference
  carries as its sender (Swedish payouts). Lowercase; None when neither is known."""
  reference = js_trim(settlement["bank_reference"] or "").lower()
  if reference:
    return reference
  connection = await load_connection_by_id(session, settlement["company_id"], settlement["connection_id"])
  words = ((connection["display_name"] if connection else None) or "").lower().split()
  return words[0] if words and len(words[0]) >= 4 else None


async def find_hand_booked_payout(session: AsyncSession, settlement: Row) -> str | None:
  """A payout already booked by hand: a bank row of the payout's amount and text (_payout_bank_text) within the window that already
  sits on a voucher, through its own pointer or through a voucher link (a row bulk-booked into a samlingsverifikat or split over
  several verifikat carries no pointer, only a 'bank_line' link). Answers that voucher; None when there is no text to look for."""
  needle = await _payout_bank_text(session, settlement)
  if not needle:
    return None
  rows = await read_rows(
    session,
    """
    SELECT t.description, t.original_description,
           COALESCE(t.journal_entry_id, (SELECT l.journal_entry_id FROM transaction_voucher_links l
                                          WHERE l.transaction_id = t.id AND l.company_id = t.company_id AND COALESCE(l.role, 'bank_line') = 'bank_line'
                                          LIMIT 1)) AS voucher_id
      FROM transactions t
     WHERE t.company_id = CAST(:c AS uuid) AND t.date BETWEEN CAST(:since AS text)::date AND CAST(:until AS text)::date AND t.amount = :amount
     LIMIT 50
    """,
    c=settlement["company_id"],
    since=add_days_iso(settlement["payment_date"], -SETTLEMENT_DUPLICATE_WINDOW_DAYS),
    until=add_days_iso(settlement["payment_date"], SETTLEMENT_DUPLICATE_WINDOW_DAYS),
    amount=round_ore(settlement["amount"]),
  )
  return next(
    (row["voucher_id"] for row in rows if row["voucher_id"] and needle in f"{row['description'] or ''} {row['original_description'] or ''}".lower()), None
  )


async def _load_collected_for_cases(session: AsyncSession, company_id: str, case_ids: Sequence[str]) -> list[Row]:
  """The collected payments of the payout's cases. A payment counts as booked only while its C voucher is posted: a rebook that died
  between its storno and its release leaves the payment marked booked on a reversed voucher, and a payout must never clear the
  capital of a voucher the books no longer hold (the clearing account would go short). Such a payment reads as waiting for a person
  until the rebook is finished."""
  rows = await read_rows(
    session,
    """
    SELECT p.*, e.status AS voucher_status FROM collection_collected_payments p
      LEFT JOIN journal_entries e ON e.id = p.journal_entry_id AND e.company_id = p.company_id
     WHERE p.company_id = CAST(:c AS uuid) AND p.case_id = ANY(CAST(:ids AS uuid[]))
    """,
    c=company_id,
    ids=list(case_ids),
  )
  return [{**row, "status": "needs_review"} if row["status"] == "booked" and row["voucher_status"] not in (None, "posted") else row for row in rows]


async def _plan_for(
  session: AsyncSession,
  settlement: Row,
  connection: Mapping[str, Any],
  lines: Sequence[Row],
  case_ids_by_position: Mapping[int, list[str]],
  *,
  simulate: Sequence[Mapping[str, Any]] | None = None,
  vat_invoice_accepted: bool | None = None,
) -> SettlementPlan:
  """The planner's input from the payout, its lines and its cases' collected payments: the one place both the booking and the
  read-only preview build it, so a preview shows the voucher the booking posts. `simulate` is the preview's account choices: with it,
  pending collected payments count as booked (the booking books them first) and the choices apply without being written."""
  company_id = settlement["company_id"]
  case_ids = list(dict.fromkeys(case_id for ids in case_ids_by_position.values() for case_id in ids))
  collected = await _load_collected_for_cases(session, company_id, case_ids) if case_ids else []

  def chosen_for(line: Row) -> ChosenAccounts | None:
    choice = next((c for c in simulate or () if c["position"] == line["position"]), None)
    if choice is not None:
      account, vat_account = choice.get("accountNumber"), choice.get("vatAccountNumber")
      return ChosenAccounts(line["account_number"] if account is None else account, line["vat_account_number"] if vat_account is None else vat_account)
    return ChosenAccounts(line["account_number"], line["vat_account_number"]) if line["account_chosen_by"] else None

  return plan_settlement_voucher(
    SettlementPlanInput(
      settlement_id=settlement["id"],
      amount=settlement["amount"],
      currency=settlement["currency"],
      payment_date=settlement["payment_date"],
      provider_status_ok=settlement["provider_status_ok"],
      lines=[
        SettlementLineInput(
          position=line["position"],
          kind=line["kind"],
          in_payout=line["in_payout"],
          recipient=line["recipient"],
          amount=line["amount"],
          tax_amount=line["tax_amount"],
          case_ids=case_ids_by_position.get(line["position"], []),
          chosen=chosen_for(line),
        )
        for line in lines
      ],
      collected=[
        CollectedCapitalInput(
          id=p["id"],
          case_id=p["case_id"],
          status="booked" if simulate is not None and p["status"] == "pending" else p["status"],
          capital_paid=p["capital_paid"],
          paid_at=p["paid_at"],
          settlement_id=p["settlement_id"],
        )
        for p in collected
      ],
      clearing_account=connection["clearing_account"],
      payout_account=connection["payout_account"],
      vat_registered=await _company_vat_registered(session, company_id),
      vat_invoice_accepted=await _vat_invoice_accepted(connection["route"], vat_invoice_accepted),
    )
  )


async def preview_settlement_voucher(
  session: AsyncSession, company_id: Any, settlement_id: str, choices: Sequence[Mapping[str, Any]] = (), *, vat_invoice_accepted: bool | None = None
) -> SettlementPlan | None:
  """The voucher booking this payout would post now, read only: nothing is written, claimed or booked. Pending collected payments of
  its cases count as booked (the booking books them first) and the given account choices ({position, accountNumber?,
  vatAccountNumber?}) apply as if recorded. None when the payout or its connection is not found."""
  settlement = await load_settlement(session, company_id, settlement_id)
  if settlement is None:
    return None
  connection = await load_connection_by_id(session, company_id, settlement["connection_id"])
  if connection is None:
    return None
  lines = await load_settlement_lines(session, company_id, settlement["id"])
  case_ids = await _line_case_ids(session, settlement["company_id"], lines)
  return await _plan_for(session, settlement, connection, lines, case_ids, simulate=choices, vat_invoice_accepted=vat_invoice_accepted)


async def book_settlement(session: AsyncSession, company_id: Any, settlement_id: str, *, user_id: Any, log: Any = None) -> dict[str, Any]:
  """bookSettlement: `{ok: True, journalEntryId, alreadyBooked, acknowledged}`, or `{ok: False, outcome}` with outcome
  'needs_mapping' (plus `reason` and `issues`), 'not_found', 'not_bookable', 'busy' or 'document_unavailable'."""
  raise PortStub("src/lib/collections/settlements.ts:bookSettlement")


async def resolve_possible_duplicate(
  session: AsyncSession, company_id: Any, settlement_id: str, *, user_id: Any, resolution: str, reason: str | None = None, log: Any = None
) -> dict[str, Any]:
  """resolvePossibleDuplicate: `{ok: True, resolution: 'not_duplicate', booking}` (book_settlement's answer), `{ok: True,
  resolution: 'handled_elsewhere'}`, or `{ok: False, outcome}` with outcome 'not_found', 'not_possible_duplicate', 'busy' or
  'invalid_reason'."""
  raise PortStub("src/lib/collections/settlements.ts:resolvePossibleDuplicate")
