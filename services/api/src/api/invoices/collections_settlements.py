"""Port of src/lib/collections/settlements.ts: the collections provider's payouts (settlements): import, booking and the
acknowledgement back to the provider. Rows and answers are mappings with the columns' names and the TypeScript's keys.

Import: the payouts since the last one stored (with an overlap) are read through the company's adapter, and each new one is stored
once with its lines, each line tied to the case and invoice it belongs to (merged cases through their original invoices). The
provider's free text never enters the books or this table: it can name the debtor.

Booking (one voucher per payout, source_type collection_settlement, dated the payout day): the cases' collected payments are booked
first (step C, collected_payments.py), then plan_settlement_voucher decides every line's account, the balance and the per-case
reconciliation. Anything it cannot decide leaves the payout in needs_mapping with the reason, for a person in the settlements view.
Before the voucher: a payout already booked by hand (a bank row with the payout's reference and amount that is already on a voucher)
is refused as a possible duplicate, and the provider's settlement PDF is archived; it becomes the voucher's underlag. After it: the
collected payments it settles are tied to it, and the provider is told the payout is booked (retried by the sync run until it
answers).

Accounted committed each of these writes; here a booking is one savepoint, so a failure undoes all of it and the next attempt starts
over. What is written is committed before the provider hears about it. A payout whose voucher exists already is still finished without
a second one.

Booking is a person's click, or automatic for companies that turned on auto_book_settlements. Import, booking and the acknowledgement
are obligation paths: they run whatever the start gates say.
"""

import base64
import hashlib
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, posting_port
from api.bookkeeping.document_service import upload_document
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.service import is_accounts_not_in_chart_error, is_bookkeeping_error
from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.db import DBContext, set_session_context
from api.common.invariants.uuid import UUID_PATTERN
from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.invoices.collected_payments import book_collected_payment, load_unbooked_collected_payments
from api.invoices.collections_catalogue import get_collections_provider
from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_port import CollectionsRoute
from api.invoices.collections_rows import Row, failure_text, insert_once, insert_row, read_row, read_rows, table_of, update_rows
from api.invoices.collections_service_deps import AdapterFor, adapter_for_connection, call_context, land, load_connection_by_id
from api.invoices.collections_settlement_posting import (
  ChosenAccounts,
  CollectedCapitalInput,
  SettlementLineInput,
  SettlementPlan,
  SettlementPlanInput,
  SettlementPlanIssue,
  SettlementVoucher,
  plan_settlement_voucher,
)
from api.invoices.collections_underlag import copy_document_to_voucher, link_document_once
from api.logging import Logger
from api.models.platform import CollectionCollectedPayment, CollectionSettlement, CollectionSettlementLine
from api.money import round_ore
from api.transactions.link_journal_entry import link_transaction_to_journal_entry
from api.worker import AsyncSessionMaker

_default_log = structlog.get_logger("collections/settlements")

_SETTLEMENTS = table_of(CollectionSettlement)
_LINES = table_of(CollectionSettlementLine)
_COLLECTED = table_of(CollectionCollectedPayment)

SETTLEMENT_VAT_INVOICE_ACCEPTED = False
"""Whether the ledger accepts the provider's settlement as a valid VAT invoice for the fees it withholds. Off until the accountant has
seen a Swedish sample settlement: until then the VAT on the provider's fees always waits for a person (2641 or 6062), whatever the
catalogue's settlementIsVatInvoice says. Turning it on is a reviewed code change, not a setting."""

SETTLEMENT_FIRST_LOOKBACK_DAYS = 120
"""The first import reaches this far back; later ones from the last payout stored, less the overlap."""
SETTLEMENT_LIST_OVERLAP_DAYS = 14

SETTLEMENT_BOOKING_LEASE_MS = 3 * 60_000
"""How long one booking holds its payout."""

SETTLEMENT_DUPLICATE_WINDOW_DAYS = 5
"""The duplicate guard looks for a hand-booked payout this many days either side of the payout day."""

SETTLEMENT_BANK_LINK_WINDOW_DAYS = 3
"""The payout's bank row is looked for this many days either side of the payout day."""

SETTLEMENT_BANK_LINK_RETRY_DAYS = 14
"""Booked payouts whose bank row has not been found are looked for again this long (the bank feed can lag)."""

SETTLEMENT_IGNORED_REASON_MAX = 500

_HANDLED_ELSEWHERE_REASONS = frozenset({"possible_duplicate", "unknown_case"})
"""Why a waiting payout may be marked as handled elsewhere: booked by hand already, or a claim the books do not know (one handed to the
provider outside Fortknox)."""

# Whole words: "blocked" (another refusal) is not a locked period.
_LOCKED = js_re(r"\block(ed)?\b|låst|stängd|\bclosed\b", "i")


async def _archive_document(session: AsyncSession, *, company_id: Any, user_id: Any, document: Mapping[str, Any]) -> str:
  """Archive the settlement PDF; answers the document id."""
  data = base64.b64decode(document["base64"])
  if hashlib.sha256(data).hexdigest() != document["sha256"]:
    raise RuntimeError("settlement document does not match its checksum")
  uploaded = await upload_document(
    session,
    user_id,
    company_id,
    {"name": document["filename"], "buffer": data, "type": document["contentType"] or "application/pdf"},
    {"upload_source": "system", "extractionOwner": "none"},
  )
  return str(uploaded["id"])


@dataclass(frozen=True, slots=True)
class SettlementServiceDeps:
  now: datetime | None = None
  adapter_for: AdapterFor | None = None
  # Overrides the ledger's acceptance of the settlement as a VAT invoice (tests).
  vat_invoice_accepted: bool | None = None
  archive_document: Callable[..., Awaitable[str]] = _archive_document
  # Copies the archived settlement PDF onto a C voucher it settles.
  copy_document: Callable[..., Awaitable[str]] = copy_document_to_voucher
  # Links the payout's bank row to the payout voucher.
  link_bank_row: Callable[[AsyncSession, Any, Any, dict[str, Any]], Awaitable[Mapping[str, Any]]] = link_transaction_to_journal_entry
  # Books a collected payment (step C) before the payout.
  book_collected: Callable[..., Awaitable[Any]] = book_collected_payment
  log: Logger = _default_log

  def current(self) -> datetime:
    return self.now or datetime.now(UTC)


_DEPS = SettlementServiceDeps()


def collection_settlement_business_event(settlement: Mapping[str, Any], document_id: str | None) -> dict[str, Any]:
  """A payout's business event for the posting port (sale.payout_settled, as a PSP payout): what the provider collected for the
  company's invoices, net of what it kept, reaching the bank on the payment date. SEK only (the planner refuses another currency); the
  amount is the payout. No subject (a settlement has no typed handle; the verifikat's source_id names it) and no party (the provider
  has no counterparty row). The fees' ingående moms stays in the lines. The underlag is the provider's settlement document. Built only
  while posting events are on."""
  amount = abs(settlement["amount"])
  return {
    "kind": "sale.payout_settled",
    "category": None,
    "occurredOn": settlement["payment_date"],
    "currency": "SEK",
    "amount": amount,
    "amountSek": amount,
    "taxAmounts": [],
    "evidence": {"direction": "in", **({"document_id": document_id} if document_id else {})},
    "mappingVersion": mapping_version("collectionsSettlement"),
    "jurisdiction": "SE",
  }


# ── Import ───────────────────────────────────────────────────────────────────────────────────────────────────────


async def _cases_by_ref(session: AsyncSession, company_id: str, refs: Sequence[str]) -> dict[str, Row]:
  """loadCaseIndex's byRef: the company's cases by provider reference."""
  if not refs:
    return {}
  rows = await read_rows(
    session,
    """
    SELECT id, invoice_id, provider_case_ref FROM collection_cases
     WHERE company_id = CAST(:c AS uuid) AND provider_case_ref = ANY(CAST(:refs AS text[]))
    """,
    c=company_id,
    refs=list(refs),
  )
  return {row["provider_case_ref"]: row for row in rows}


async def _own_invoice_ids(session: AsyncSession, company_id: str, refs: Sequence[str]) -> set[str]:
  """The invoice ids among `refs` that are the company's own."""
  ids = [ref for ref in dict.fromkeys(refs) if UUID_PATTERN.search(ref)]
  if not ids:
    return set()
  rows = await read_rows(session, "SELECT id FROM invoices WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))", c=company_id, ids=ids)
  return {row["id"] for row in rows}


async def _settlement_line_rows(session: AsyncSession, company_id: str, settlement_id: str, lines: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """The settlement's lines as rows, each tied to the company's own case and invoice where it can be."""
  own = await _own_invoice_ids(session, company_id, [ref for line in lines for ref in (line["invoiceRef"], *line["originalInvoiceRefs"]) if ref])
  by_ref = await _cases_by_ref(session, company_id, list(dict.fromkeys(line["caseRef"] for line in lines if line["caseRef"])))
  by_invoice = await _newest_case_by_invoice(session, company_id, list(own))

  def row(position: int, line: Mapping[str, Any]) -> dict[str, Any]:
    invoice_id = line["invoiceRef"] if line["invoiceRef"] in own else None
    case = by_ref.get(line["caseRef"]) if line["caseRef"] else None
    return {
      "company_id": company_id,
      "settlement_id": settlement_id,
      "position": position,
      "kind": line["kind"],
      "in_payout": line["inPayout"],
      "recipient": line["recipient"],
      "amount": round_ore(line["amount"]),
      "tax_amount": round_ore(line["taxAmount"]),
      "provider_case_ref": js_slice(line["caseRef"], 128) if line["caseRef"] else None,
      "case_id": case["id"] if case else by_invoice.get(invoice_id) if invoice_id else None,
      "invoice_id": invoice_id or (case["invoice_id"] if case else None),
      "original_invoice_ids": [UUID(ref) for ref in dict.fromkeys(line["originalInvoiceRefs"]) if ref in own],
      "provider_type": js_slice(line["providerType"], 128),
      # The provider's free text can name the debtor: never stored.
      "description": None,
    }

  return [row(position, line) for position, line in enumerate(lines)]


async def store_settlement(session: AsyncSession, connection: Mapping[str, Any], settlement: Mapping[str, Any]) -> str | None:
  """Store one settlement and its lines, once and whole. Answers the row id, or None when the company already holds it. A settlement
  the provider marks as not valid is stored as failed and never booked."""
  company_id, settlement_id = connection["company_id"], str(uuid4())
  async with session.begin_nested():
    stored = await insert_once(
      session,
      CollectionSettlement,
      {
        "id": settlement_id,
        "company_id": company_id,
        "connection_id": connection["id"],
        "provider_settlement_ref": js_slice(settlement["settlementRef"], 128),
        "payment_date": settlement["paymentDate"],
        "settlement_date": settlement["settlementDate"],
        "amount": round_ore(settlement["amount"]),
        "currency": settlement["currency"],
        "provider_status_ok": settlement["statusOk"],
        "provider_status_code": js_slice(settlement["statusCode"], 64),
        "bank_reference": js_slice(settlement["bankReference"], 140) if settlement["bankReference"] else None,
        "status": "received" if settlement["statusOk"] else "failed",
        "raw": settlement["raw"],
      },
      ["company_id", "provider_settlement_ref"],
    )
    if not stored:
      return None
    for line in await _settlement_line_rows(session, company_id, settlement_id, settlement["lines"]):
      await insert_row(session, CollectionSettlementLine, line)
  return settlement_id


async def _import_since(session: AsyncSession, company_id: str, now: datetime) -> str:
  """The day the next payout list starts from: the last payout stored less the overlap, else the first lookback."""
  row = await read_row(session, "SELECT max(payment_date) AS last FROM collection_settlements WHERE company_id = CAST(:c AS uuid)", c=company_id)
  last = row["last"] if row else None
  return add_days_iso(last, -SETTLEMENT_LIST_OVERLAP_DAYS) if last else add_days_iso(today_iso_stockholm(now), -SETTLEMENT_FIRST_LOOKBACK_DAYS)


async def import_settlements(session: AsyncSession, connection: Mapping[str, Any], deps: SettlementServiceDeps = _DEPS) -> dict[str, int]:
  """Read the company's payouts from the provider and store the new ones, each committed on its own. Answers {listed, stored}."""
  adapter, ctx = adapter_for_connection(deps.adapter_for, connection), call_context(connection["company_id"], connection)
  summaries = await adapter.settlements(ctx, {"since": await _import_since(session, connection["company_id"], deps.current())})
  refs = list(dict.fromkeys(summary["settlementRef"] for summary in summaries))
  known = await read_rows(
    session,
    """
    SELECT provider_settlement_ref AS ref FROM collection_settlements
     WHERE company_id = CAST(:c AS uuid) AND provider_settlement_ref = ANY(CAST(:refs AS text[]))
    """,
    c=connection["company_id"],
    refs=refs,
  )
  stored = 0
  for ref in refs:
    if any(row["ref"] == ref for row in known):
      continue
    settlement = await adapter.settlement(ctx, {"settlementRef": ref})
    if settlement["settlementRef"] != ref:
      deps.log.warning("provider answered another settlement than the one asked for; not stored", connectionId=connection["id"])
    elif await store_settlement(session, connection, settlement):
      await land(session)
      stored += 1
  return {"listed": len(summaries), "stored": stored}


# ── Reading and planning ─────────────────────────────────────────────────────────────────────────────────────────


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


# ── Booking ──────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Booking:
  session: AsyncSession
  settlement: Row
  connection: Row
  user_id: str | None
  now: datetime
  deps: SettlementServiceDeps

  @property
  def company_id(self) -> str:
    return self.settlement["company_id"]

  @property
  def acting_user(self) -> str:
    return self.user_id or _connection_user(self.connection)

  async def write(self, values: Mapping[str, Any]) -> None:
    await _update_settlement(self.session, self.settlement, values)

  async def needs_mapping(self, reason: str, issues: Sequence[SettlementPlanIssue] = ()) -> dict[str, Any]:
    await self.write({"status": "needs_mapping", "needs_mapping_reason": js_slice(reason, 200), "booking_lease_until": None})
    self.deps.log.info("settlement needs a person", settlementId=self.settlement["id"], reason=reason)
    found = [{"reason": issue.reason, "position": issue.position} for issue in issues]
    return {"ok": False, "outcome": "needs_mapping", "reason": reason, "issues": found}


def _connection_user(connection: Mapping[str, Any]) -> str:
  return connection["user_id"] or connection["consented_by"]


async def _update_settlement(session: AsyncSession, settlement: Mapping[str, Any], values: Mapping[str, Any]) -> None:
  c = _SETTLEMENTS.c
  await update_rows(session, CollectionSettlement, values, c.company_id == settlement["company_id"], c.id == settlement["id"])


async def _find_payout_voucher(session: AsyncSession, settlement: Row) -> str | None:
  """The posted payout voucher of a settlement, if one exists (a run that died after booking)."""
  row = await read_row(
    session,
    """
    SELECT id FROM journal_entries
     WHERE company_id = CAST(:c AS uuid) AND source_type = 'collection_settlement' AND source_id = CAST(:s AS uuid) AND status = 'posted' LIMIT 1
    """,
    c=settlement["company_id"],
    s=settlement["id"],
  )
  return row["id"] if row else None


def _booking_failure_reason(error: Exception) -> str | None:
  if is_accounts_not_in_chart_error(error):
    return "account_not_in_chart"
  if _LOCKED.search(failure_text(error)):
    return "period_locked"
  if is_bookkeeping_error(error):
    code = getattr(error, "code", None)
    return code.lower() if isinstance(code, str) else "booking_failed"
  return None


async def acknowledge_settlement(
  session: AsyncSession, connection: Mapping[str, Any], settlement: Mapping[str, Any], deps: SettlementServiceDeps = _DEPS
) -> bool:
  """Tell the provider a booked payout is in the books (its bookkeep mark), once the books are committed. Best-effort: the sync run
  retries until the provider answers."""
  entry_id = settlement["journal_entry_id"]
  if not entry_id:
    return False
  await land(session)
  try:
    adapter = adapter_for_connection(deps.adapter_for, connection)
    await adapter.mark_settlement_booked(
      call_context(connection["company_id"], connection),
      {
        # Per voucher: a payout booked again after a storno is told again.
        "idempotencyKey": f"{settlement['id']}:{entry_id}",
        "settlementRef": settlement["provider_settlement_ref"],
        "internalRef": entry_id,
      },
    )
  except Exception as error:
    code = error.code if isinstance(error, CollectionsError) else None
    deps.log.warning("settlement booked mark not accepted yet", settlementId=settlement["id"], code=code, error=failure_text(error))
    return False
  await _update_settlement(session, settlement, {"provider_acknowledged_at": deps.current()})
  return True


async def book_settlement(
  session: AsyncSession,
  company_id: Any,
  settlement_id: str,
  *,
  user_id: Any,
  log: Logger | None = None,
  deps: SettlementServiceDeps = _DEPS,
) -> dict[str, Any]:
  """Book one payout (step D). `user_id` is the person who clicked, None for the automatic booking. Safe to call twice: a booked payout
  answers alreadyBooked, a booking in flight answers busy, and a payout whose voucher exists (a run that died after booking) is finished
  without a second voucher.

  Answers `{ok: True, journalEntryId, alreadyBooked, acknowledged}`, or `{ok: False, outcome}` with outcome 'needs_mapping' (plus
  `reason` and `issues`), 'not_found', 'not_bookable', 'busy' or 'document_unavailable'. A failure undoes what the booking wrote and
  leaves the payout for the next attempt."""
  deps = replace(deps, log=log) if log else deps
  settlement = await load_settlement(session, company_id, settlement_id)
  connection = await load_connection_by_id(session, company_id, settlement["connection_id"]) if settlement else None
  if settlement is None or connection is None:
    return {"ok": False, "outcome": "not_found"}
  if settlement["status"] == "booked":
    acknowledged = bool(settlement["provider_acknowledged_at"]) or await acknowledge_settlement(session, connection, settlement, deps)
    return {"ok": True, "journalEntryId": settlement["journal_entry_id"], "alreadyBooked": True, "acknowledged": acknowledged}
  if settlement["status"] in ("failed", "ignored"):
    return {"ok": False, "outcome": "not_bookable"}

  now = deps.current()
  async with session.begin_nested():
    claimed = await _claim(session, settlement, now)
    if claimed is None:
      return {"ok": False, "outcome": "busy"}
    booking = _Booking(session, claimed, connection, str(user_id) if user_id else None, now, deps)
    result = await _book(booking)
  if not result["ok"]:
    return result
  booked = {**claimed, "journal_entry_id": result["journalEntryId"]}
  await link_payout_bank_row(session, booked, booking.acting_user, deps)
  return {**result, "acknowledged": await acknowledge_settlement(session, connection, booked, deps)}


async def _claim(session: AsyncSession, settlement: Row, now: datetime) -> Row | None:
  """Take the payout's lease, free when it was never taken or has run out, and answer the payout as it now stands: another booking holds
  the row's lock, not a committed lease, so this waits for it and what was read before (its archived document) may be stale."""
  c = _SETTLEMENTS.c
  claimed = await update_rows(
    session,
    CollectionSettlement,
    {"booking_lease_until": now + timedelta(milliseconds=SETTLEMENT_BOOKING_LEASE_MS)},
    c.company_id == settlement["company_id"],
    c.id == settlement["id"],
    c.status.in_(["received", "needs_mapping"]),
    c.booking_lease_until.is_(None) | (c.booking_lease_until < now),
  )
  return claimed[0] if claimed else None


async def _book(booking: _Booking) -> dict[str, Any]:
  session, settlement, connection, deps = booking.session, booking.settlement, booking.connection, booking.deps
  company_id = booking.company_id
  lines = await load_settlement_lines(session, company_id, settlement["id"])
  case_ids_by_position = await _line_case_ids(session, company_id, lines)
  case_ids = list(dict.fromkeys(case_id for ids in case_ids_by_position.values() for case_id in ids))

  # Step C first: the collected payments of the payout's cases.
  if case_ids:
    for payment in await load_unbooked_collected_payments(session, company_ids=[company_id], case_ids=case_ids):
      await deps.book_collected(session, company_id, payment["id"], user_id=booking.user_id, log=deps.log, now=deps.now)
  plan = await _plan_for(session, settlement, connection, lines, case_ids_by_position, vat_invoice_accepted=deps.vat_invoice_accepted)
  await _record_line_accounts(session, lines, plan)

  document_id: str | None = settlement["document_attachment_id"]
  # A run that died after the voucher: finish it, never book twice.
  existing = await _find_payout_voucher(session, settlement)
  if existing:
    return await _finish_booked(booking, existing, document_id, plan, already_booked=True)
  if not isinstance(plan, SettlementVoucher):
    return await booking.needs_mapping(plan.reason, plan.issues)

  # A person who confirmed it is not a duplicate is not asked again.
  if not settlement["duplicate_cleared_at"] and await find_hand_booked_payout(session, settlement):
    return await booking.needs_mapping("possible_duplicate")
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, settlement["payment_date"])
  if not fiscal_period_id:
    return await booking.needs_mapping("no_fiscal_period")

  if not document_id:
    try:
      document = await adapter_for_connection(deps.adapter_for, connection).settlement_document(
        call_context(company_id, connection), {"settlementRef": settlement["provider_settlement_ref"]}
      )
    except Exception as error:
      if isinstance(error, CollectionsError) and not error.retryable:
        return await booking.needs_mapping("document_unavailable")
      deps.log.warning("settlement document not available yet", settlementId=settlement["id"], error=failure_text(error))
      await booking.write({"booking_lease_until": None})
      return {"ok": False, "outcome": "document_unavailable"}
    document_id = await deps.archive_document(session, company_id=company_id, user_id=booking.acting_user, document=document)
    await booking.write({"document_attachment_id": document_id})

  reference = f" {settlement['bank_reference']}" if settlement["bank_reference"] else ""
  try:
    # Through the posting port: the engine gets this input unchanged; while posting events are on, the payout's event is recorded and
    # linked to the draft before a voucher number is drawn.
    async with session.begin_nested():
      entry = await posting_port.post_journal_entry(
        session,
        company_id,
        booking.acting_user,
        event=lambda: collection_settlement_business_event(settlement, document_id),
        input_={
          "fiscal_period_id": fiscal_period_id,
          "entry_date": settlement["payment_date"],
          "description": js_slice(f"Utbetalning från {connection['display_name'] or 'inkassobolaget'}{reference}", 200),
          "source_type": "collection_settlement",
          "source_id": settlement["id"],
          "lines": plan.lines,
        },
      )
  except Exception as error:
    # Another booking won the one live payout voucher.
    raced = await _find_payout_voucher(session, settlement)
    if raced:
      return await _finish_booked(booking, raced, document_id, plan, already_booked=True)
    reason = _booking_failure_reason(error)
    if reason is None:
      raise
    return await booking.needs_mapping(reason)
  return await _finish_booked(booking, str(entry["id"]), document_id, plan, already_booked=False)


async def _record_line_accounts(session: AsyncSession, lines: Sequence[Row], plan: SettlementPlan) -> None:
  """Write the accounts the plan resolved onto lines no person chose for."""
  by_position = {line["position"]: line for line in lines if not line["account_chosen_by"]}
  for accounts in plan.line_accounts:
    line = by_position.get(accounts.position)
    if line is None or (line["account_number"], line["vat_account_number"]) == (accounts.account, accounts.vat_account):
      continue
    await update_rows(
      session,
      CollectionSettlementLine,
      {"account_number": accounts.account, "vat_account_number": accounts.vat_account},
      _LINES.c.company_id == line["company_id"],
      _LINES.c.id == line["id"],
    )


async def _copy_document_to_collected(booking: _Booking, document_id: str | None, settles: Sequence[str]) -> None:
  """The settlement PDF is underlag of every C voucher it settles too: a document row links to one voucher, so each C voucher gets its
  own archived copy. Idempotent (copy_document_to_voucher's id is deterministic per settlement, voucher and content)."""
  if not document_id:
    return
  rows = await read_rows(
    booking.session,
    """
    SELECT DISTINCT journal_entry_id FROM collection_collected_payments
     WHERE company_id = CAST(:c AS uuid) AND journal_entry_id IS NOT NULL AND (id = ANY(CAST(:ids AS uuid[])) OR settlement_id = CAST(:s AS uuid))
    """,
    c=booking.company_id,
    ids=list(settles),
    s=booking.settlement["id"],
  )
  for row in rows:
    await booking.deps.copy_document(
      booking.session,
      company_id=booking.company_id,
      user_id=booking.acting_user,
      document_id=document_id,
      journal_entry_id=row["journal_entry_id"],
      scope=f"collection-settlement:{booking.settlement['id']}",
    )


async def _finish_booked(booking: _Booking, journal_entry_id: str, document_id: str | None, plan: SettlementPlan, *, already_booked: bool) -> dict[str, Any]:
  """The voucher's underlag, the booked mark and the collected payments tied to it; answers the booking without `acknowledged`."""
  session, company_id, settlement_id, log = booking.session, booking.company_id, booking.settlement["id"], booking.deps.log
  settles = plan.settles if isinstance(plan, SettlementVoucher) else []
  await link_document_once(session, company_id, document_id, journal_entry_id, log)
  await _copy_document_to_collected(booking, document_id, settles)
  await booking.write(
    {
      "status": "booked",
      "journal_entry_id": journal_entry_id,
      "booked_at": booking.now,
      "booked_by": booking.user_id,
      "needs_mapping_reason": None,
      "booking_lease_until": None,
    }
  )
  positions = [accounts.position for accounts in plan.line_accounts if accounts.booked]
  if positions:
    c = _LINES.c
    await update_rows(
      session, CollectionSettlementLine, {"booked": True}, c.company_id == company_id, c.settlement_id == settlement_id, c.position.in_(positions)
    )
  if settles:
    c = _COLLECTED.c
    await update_rows(session, CollectionCollectedPayment, {"settlement_id": settlement_id}, c.company_id == company_id, c.id.in_(settles))
  elif not isinstance(plan, SettlementVoucher):
    log.warning("payout voucher found without a plan; its collected payments are not tied to it", settlementId=settlement_id)
  log.info("settlement booked", settlementId=settlement_id, journalEntryId=journal_entry_id, alreadyBooked=already_booked)
  return {"ok": True, "journalEntryId": journal_entry_id, "alreadyBooked": already_booked}


# ── The payout's bank row ────────────────────────────────────────────────────────────────────────────────────────


async def _payout_bank_rows(session: AsyncSession, settlement: Row, text_: str) -> list[str]:
  """The unbooked bank rows that may be the payout: its amount, near its day, carrying its text, on the bank account the payout voucher
  debits. A row of another bank account (its cash account books to another 19xx account) never explains this voucher, and linking it
  would show that account's row as booked while its ledger never got the money. A row with no cash account (older imports) stays a
  candidate; with no payout line found on the voucher, only those do."""
  rows = await read_rows(
    session,
    """
    SELECT r.id, r.description, r.original_description FROM open_bank_rows r
      LEFT JOIN cash_accounts a ON a.id = r.cash_account_id AND a.company_id = r.company_id
     WHERE r.company_id = CAST(:c AS uuid) AND r.date BETWEEN CAST(:since AS text)::date AND CAST(:until AS text)::date AND r.amount = :amount
       AND (r.cash_account_id IS NULL
            OR a.ledger_account = (SELECT l.account_number FROM journal_entry_lines l
                                    WHERE l.journal_entry_id = CAST(:e AS uuid) AND l.account_number LIKE '19%' AND l.debit_amount > 0
                                    ORDER BY l.sort_order LIMIT 1))
     LIMIT 20
    """,
    c=settlement["company_id"],
    since=add_days_iso(settlement["payment_date"], -SETTLEMENT_BANK_LINK_WINDOW_DAYS),
    until=add_days_iso(settlement["payment_date"], SETTLEMENT_BANK_LINK_WINDOW_DAYS),
    amount=round_ore(settlement["amount"]),
    e=settlement["journal_entry_id"],
  )
  return [row["id"] for row in rows if text_ in f"{row['description'] or ''} {row['original_description'] or ''}".lower()]


async def link_payout_bank_row(session: AsyncSession, settlement: Row, user_id: str, deps: SettlementServiceDeps = _DEPS) -> str:
  """Link the payout's bank row to the booked payout voucher: the one unbooked bank row _payout_bank_rows finds. It goes through the
  existing link path (link_transaction_to_journal_entry), which books nothing new and clears the row's potential_invoice_id hint, so the
  payout is never matched to an open invoice. Best-effort: the payout stays booked whatever happens here, two candidate rows are left to
  a person, and a row not in the bank feed yet is looked for again by the sync run.

  Answers 'linked', 'already_linked', 'not_found', 'ambiguous' or 'refused'."""
  settlement_id, entry_id = settlement["id"], settlement["journal_entry_id"]
  if settlement["bank_transaction_id"]:
    return "already_linked"
  if not entry_id:
    return "not_found"
  try:
    async with session.begin_nested():
      text_ = await _payout_bank_text(session, settlement)
      candidates = await _payout_bank_rows(session, settlement, text_) if text_ else []
      if not candidates:
        return "not_found"
      if len(candidates) > 1:
        deps.log.info("payout bank row is ambiguous; left to a person", settlementId=settlement_id, candidates=len(candidates))
        return "ambiguous"
      [transaction_id] = candidates
      result = await deps.link_bank_row(session, user_id, settlement["company_id"], {"transactionId": transaction_id, "journalEntryId": entry_id})
      if not result["ok"]:
        deps.log.info("payout bank row not linked", settlementId=settlement_id, code=result["code"])
        return "refused"
      c = _SETTLEMENTS.c
      await update_rows(
        session,
        CollectionSettlement,
        {"bank_transaction_id": transaction_id},
        c.company_id == settlement["company_id"],
        c.id == settlement_id,
        c.journal_entry_id == entry_id,
      )
    deps.log.info("payout bank row linked to the payout voucher", settlementId=settlement_id, transactionId=transaction_id)
    return "linked"
  except Exception as error:
    deps.log.warning("payout bank row linking failed", settlementId=settlement_id, error=failure_text(error))
    return "refused"


# ── A way out of possible_duplicate ──────────────────────────────────────────────────────────────────────────────


async def resolve_possible_duplicate(
  session: AsyncSession,
  company_id: Any,
  settlement_id: str,
  *,
  user_id: Any,
  resolution: str,
  reason: str | None = None,
  log: Logger | None = None,
  deps: SettlementServiceDeps = _DEPS,
) -> dict[str, Any]:
  """A person's answer to a payout held as a possible duplicate (a bank row of its amount and reference already sits on a voucher booked
  by hand), or to one with a line for a claim the books do not know:

    not_duplicate      the payout is booked, and the guard does not ask again (possible duplicates only);
    handled_elsewhere  the payout is marked ignored with the person's reason and never booked.

  Only for a payout in needs_mapping with one of those reasons and no booking in flight. The database writes both decisions to audit_log
  with the person (audit_collection_settlement_decision).

  Answers `{ok: True, resolution: 'not_duplicate', booking}` (book_settlement's answer), `{ok: True, resolution: 'handled_elsewhere'}`,
  or `{ok: False, outcome}` with outcome 'not_found', 'not_possible_duplicate', 'busy' or 'invalid_reason'."""
  deps = replace(deps, log=log) if log else deps
  now = deps.current()
  settlement = await load_settlement(session, company_id, settlement_id)
  if settlement is None:
    return {"ok": False, "outcome": "not_found"}
  not_duplicate = resolution == "not_duplicate"
  waiting_reason = settlement["needs_mapping_reason"] if settlement["status"] == "needs_mapping" else None
  if waiting_reason not in ({"possible_duplicate"} if not_duplicate else _HANDLED_ELSEWHERE_REASONS):
    return {"ok": False, "outcome": "not_possible_duplicate"}
  if not_duplicate:
    decision: dict[str, Any] = {"duplicate_cleared_by": str(user_id), "duplicate_cleared_at": now}
  else:
    why = js_trim(reason or "")
    if not why or js_slice(why, SETTLEMENT_IGNORED_REASON_MAX) != why:
      return {"ok": False, "outcome": "invalid_reason"}
    decision = {"status": "ignored", "ignored_reason": why, "ignored_by": str(user_id), "ignored_at": now, "booking_lease_until": None}

  c = _SETTLEMENTS.c
  updated = await update_rows(
    session,
    CollectionSettlement,
    decision,
    c.company_id == settlement["company_id"],
    c.id == settlement["id"],
    c.status == "needs_mapping",
    c.needs_mapping_reason == waiting_reason,
    c.booking_lease_until.is_(None) | (c.booking_lease_until < now),
  )
  if not updated:
    return {"ok": False, "outcome": "busy"}
  deps.log.info("possible duplicate payout resolved", settlementId=settlement["id"], resolution=resolution)
  if not not_duplicate:
    return {"ok": True, "resolution": "handled_elsewhere"}
  # The person's answer outlives a booking that fails.
  await land(session)
  return {"ok": True, "resolution": "not_duplicate", "booking": await book_settlement(session, company_id, settlement["id"], user_id=user_id, deps=deps)}


# ── The sync run's share ─────────────────────────────────────────────────────────────────────────────────────────


def _monotonic_ms() -> float:
  return time.monotonic() * 1000


@asynccontextmanager
async def _company_session(company_id: str) -> AsyncIterator[AsyncSession]:
  async with AsyncSessionMaker() as session:
    await set_session_context(session, DBContext(company_id=UUID(company_id), actor_type="cron"))
    yield session


async def _read_all(sql: str, **params: Any) -> list[Row]:
  async with AsyncSessionMaker() as session:
    return await read_rows(session, sql, **params)


async def run_settlement_sync(
  *,
  import_all: bool,
  budget_ms: float = float("inf"),
  clock: Callable[[], float] = _monotonic_ms,
  log: Logger | None = None,
  deps: SettlementServiceDeps = _DEPS,
) -> dict[str, int]:
  """The settlement work of a sync run. Every run: payouts booked but not yet acknowledged are told to the provider again, and booked
  payouts whose bank row has not been found are looked for again (SETTLEMENT_BANK_LINK_RETRY_DAYS). Once a night (`import_all`): every
  connection's payouts are imported, and the companies that turned on auto_book_settlements get their new payouts booked. A failing
  connection never stops the rest. A dark installation (no connection) makes no call. Nothing new starts once `budget_ms` (the sync run's
  time left) is spent: what is left counts as deferred and waits for the next run (an import the next night: it starts from the last
  payout stored, so nothing is lost). Opens its own sessions, one per step.

  Answers {imported, booked, needsMapping, acknowledged, bankLinked (booked payouts whose bank row was linked in this run), failed,
  deferred (steps left for the next run because the budget was spent)}."""
  deps = replace(deps, log=log) if log else deps
  summary = dict.fromkeys(("imported", "booked", "needsMapping", "acknowledged", "bankLinked", "failed", "deferred"), 0)
  started = clock()

  def has_time() -> bool:
    if clock() - started < budget_ms:
      return True
    summary["deferred"] += 1
    return False

  for settlement in await _read_all("SELECT * FROM collection_settlements WHERE status = 'booked' AND provider_acknowledged_at IS NULL LIMIT 20"):
    if not has_time():
      continue
    async with _company_session(settlement["company_id"]) as session:
      connection = await load_connection_by_id(session, settlement["company_id"], settlement["connection_id"])
      if connection and await acknowledge_settlement(session, connection, settlement, deps):
        summary["acknowledged"] += 1

  # A payout booked before its bank row reached the bank feed: look for the row again.
  unlinked = await _read_all(
    """
    SELECT * FROM collection_settlements
     WHERE status = 'booked' AND bank_transaction_id IS NULL AND payment_date >= CAST(:since AS text)::date LIMIT 20
    """,
    since=add_days_iso(today_iso_stockholm(deps.current()), -SETTLEMENT_BANK_LINK_RETRY_DAYS),
  )
  for settlement in unlinked:
    if not has_time():
      continue
    async with _company_session(settlement["company_id"]) as session:
      connection = await load_connection_by_id(session, settlement["company_id"], settlement["connection_id"])
      if connection and await link_payout_bank_row(session, settlement, settlement["booked_by"] or _connection_user(connection), deps) == "linked":
        summary["bankLinked"] += 1

  if not import_all:
    return summary
  # Connections whose payouts are still read: every one with a handle that is not ended, or ended in the last half year.
  connections = await _read_all(
    """
    SELECT * FROM collection_connections
     WHERE connection_handle IS NOT NULL AND (ended_at IS NULL OR ended_at > :ended_since)
     ORDER BY ended_at IS NOT NULL LIMIT 500
    """,
    ended_since=deps.current() - timedelta(days=183),
  )
  for connection in connections:
    if not has_time():
      continue
    company_id = connection["company_id"]
    try:
      async with _company_session(company_id) as session:
        summary["imported"] += (await import_settlements(session, connection, deps))["stored"]
    except Exception as error:
      summary["failed"] += 1
      deps.log.warning("settlement import failed", connectionId=connection["id"], error=failure_text(error))
      continue
    if not connection["auto_book_settlements"]:
      continue
    received = await _read_all(
      "SELECT id FROM collection_settlements WHERE company_id = CAST(:c AS uuid) AND status = 'received' ORDER BY payment_date LIMIT 20", c=company_id
    )
    for row in received:
      if not has_time():
        continue
      try:
        async with _company_session(company_id) as session:
          result = await book_settlement(session, company_id, row["id"], user_id=None, deps=deps)
        if result["ok"]:
          summary["booked"] += 1
        elif result["outcome"] == "needs_mapping":
          summary["needsMapping"] += 1
      except Exception as error:
        summary["failed"] += 1
        deps.log.warning("automatic settlement booking failed", settlementId=row["id"], error=failure_text(error))
  if summary["deferred"] > 0:
    deps.log.info("settlement work deferred to the next run: the run budget is spent", deferred=summary["deferred"])
  return summary
