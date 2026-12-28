"""Port of src/lib/collections/settlements-view.ts: what the payouts page and its routes read, and the one write a person makes before
booking: the account for a payout line the ledger could not place. Every query filters on the company; answers are mappings with the
TypeScript's keys."""

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.invariants import is_account_number
from api.common.zod import js_trim
from api.invoices.collections_rows import Row, read_rows, table_of, update_rows
from api.invoices.collections_settlement_posting import (
  SETTLEMENT_FEE_ACCOUNT,
  SETTLEMENT_INPUT_VAT_ACCOUNT,
  VAT_CARRYING_KINDS,
  SettlementLineAccounts,
  SettlementPlan,
  SettlementVoucher,
  line_direction,
  line_is_booked,
)
from api.invoices.collections_settlements import find_hand_booked_payout, load_settlement, load_settlement_lines, preview_settlement_voucher
from api.models.platform import CollectionSettlementLine
from api.money import round_ore

SETTLEMENTS_LIST_LIMIT = 200
"""How many of the newest payouts and collected payments the view shows beyond the ones waiting for the books: those (the rows Att göra
counts) are always all there, however old."""

PAYMENT_STATUSES_TO_BOOK = ("pending", "needs_review")
"""PAYMENT_STATUSES_TO_BOOK of settlements-ui.ts: the collected payments still waiting for the books."""
SETTLEMENT_STATUSES_TO_BOOK = ("received", "needs_mapping")
"""SETTLEMENT_STATUSES_TO_BOOK of settlements-ui.ts: the payouts still waiting for the books."""

SETTLEMENT_VAT_CHOICES = (SETTLEMENT_INPUT_VAT_ACCOUNT, SETTLEMENT_FEE_ACCOUNT)
"""The VAT on the provider's fees books to deductible input VAT or, when it is not deductible, to the fee account."""

_CHOOSABLE_KINDS = frozenset(
  {
    "interest_to_creditor",
    "fee_to_creditor",
    "cost_refund_to_creditor",
    "agency_commission",
    "agency_fee_vat",
    "fee_charged_to_creditor",
    "court_fee",
    "supplier_invoice_setoff",
    "excess_direct_payment",
    "unknown",
  }
)
"""Kinds a person may place on another account; principal always books to the clearing account."""

_LINES = table_of(CollectionSettlementLine)


def _settlement_item(row: Row, vouchers: Mapping[str, str]) -> dict[str, Any]:
  return {
    "id": row["id"],
    "providerSettlementRef": row["provider_settlement_ref"],
    "paymentDate": row["payment_date"],
    "amount": row["amount"],
    "currency": row["currency"],
    "status": row["status"],
    "needsMappingReason": row["needs_mapping_reason"],
    "journalEntryId": row["journal_entry_id"],
    "bankReference": row["bank_reference"],
    "acknowledged": row["provider_acknowledged_at"] is not None,
    # A person confirmed it is not a duplicate of a voucher booked by hand.
    "duplicateCleared": row["duplicate_cleared_at"] is not None,
    # Why a person marked it as handled elsewhere (status ignored).
    "ignoredReason": row["ignored_reason"],
    # The payout voucher as the books number it ("C12"), None while not booked.
    "voucher": vouchers.get(row["journal_entry_id"]) if row["journal_entry_id"] else None,
  }


def _collected_item(row: Row, vouchers: Mapping[str, str], invoices: Mapping[str, Row]) -> dict[str, Any]:
  invoice = invoices.get(row["invoice_id"])
  return {
    "id": row["id"],
    "caseId": row["case_id"],
    "invoiceId": row["invoice_id"],
    "paidAt": row["paid_at"],
    "capitalPaid": row["capital_paid"],
    "toAgency": row["to_agency"],
    "status": row["status"],
    "reviewReason": row["review_reason"],
    "journalEntryId": row["journal_entry_id"],
    "settlementId": row["settlement_id"],
    "invoiceNumber": invoice["invoice_number"] if invoice else None,
    "customerName": (invoice["customer_name"] or None) if invoice else None,
    # The payment's voucher as the books number it, None while not booked.
    "voucher": vouchers.get(row["journal_entry_id"]) if row["journal_entry_id"] else None,
  }


async def _load_voucher_numbers(session: AsyncSession, company_id: str, ids: Sequence[str | None]) -> dict[str, str]:
  """Voucher numbers ("C12") of the given journal entries of the company."""
  unique = list(dict.fromkeys(i for i in ids if i))
  if not unique:
    return {}
  rows = await read_rows(
    session,
    "SELECT id, voucher_series, voucher_number FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
    c=company_id,
    ids=unique,
  )
  return {row["id"]: label for row in rows if (label := format_voucher(row)) != "-"}


async def _load_invoice_labels(session: AsyncSession, company_id: str, ids: Sequence[str]) -> dict[str, Row]:
  """Invoice numbers and customer names of the given invoices of the company."""
  if not ids:
    return {}
  rows = await read_rows(
    session,
    """
    SELECT i.id, i.invoice_number, c.name AS customer_name
      FROM invoices i LEFT JOIN customers c ON c.id = i.customer_id AND c.company_id = i.company_id
     WHERE i.company_id = CAST(:c AS uuid) AND i.id = ANY(CAST(:ids AS uuid[]))
    """,
    c=company_id,
    ids=list(dict.fromkeys(ids)),
  )
  return {row["id"]: row for row in rows}


async def _load_provider_name(session: AsyncSession, company_id: str) -> str | None:
  """The provider's display name for the view: the live connection's, else the latest connection's (a payout can arrive after a
  disconnect), else None."""
  rows = await read_rows(
    session,
    "SELECT display_name, state FROM collection_connections WHERE company_id = CAST(:c AS uuid) ORDER BY created_at DESC LIMIT 10",
    c=company_id,
  )
  named = [(row["state"], name) for row in rows if (name := js_trim(row["display_name"] or ""))]
  return next((name for state, name in named if state != "disconnected"), named[0][1] if named else None)


async def _load_waiting_and_newest(
  session: AsyncSession,
  table: Literal["collection_settlements", "collection_collected_payments"],
  company_id: str,
  statuses: Sequence[str],
  date_column: Literal["payment_date", "paid_at"],
  newest: str,
) -> list[Row]:
  """Every row still waiting for the books and the newest SETTLEMENTS_LIST_LIMIT of them all (by `newest`), newest first."""
  return await read_rows(
    session,
    f"""
    SELECT * FROM {table}
     WHERE company_id = CAST(:c AS uuid)
       AND (status = ANY(CAST(:statuses AS text[]))
            OR id IN (SELECT id FROM {table} WHERE company_id = CAST(:c AS uuid) ORDER BY {newest} LIMIT :limit))
     ORDER BY {date_column} DESC, id
    """,
    c=company_id,
    statuses=list(statuses),
    limit=SETTLEMENTS_LIST_LIMIT,
  )


async def load_settlements_overview(session: AsyncSession, company_id: Any) -> dict[str, Any]:
  """loadSettlementsOverview: the company's payouts and collected payments, newest first: every one still waiting for the books (what
  Att göra counts), and the newest SETTLEMENTS_LIST_LIMIT of the rest."""
  company = str(company_id)
  settlements = await _load_waiting_and_newest(
    session, "collection_settlements", company, SETTLEMENT_STATUSES_TO_BOOK, "payment_date", "payment_date DESC, provider_settlement_ref DESC"
  )
  collected = await _load_waiting_and_newest(session, "collection_collected_payments", company, PAYMENT_STATUSES_TO_BOOK, "paid_at", "paid_at DESC")
  vouchers = await _load_voucher_numbers(session, company, [row["journal_entry_id"] for row in (*settlements, *collected)])
  invoices = await _load_invoice_labels(session, company, [row["invoice_id"] for row in collected])
  return {
    "provider": await _load_provider_name(session, company),
    "settlements": [_settlement_item(row, vouchers) for row in settlements],
    "collectedPayments": [_collected_item(row, vouchers, invoices) for row in collected],
  }


def _line_choice(line: Row, *, ask: bool, has_vat_line: bool, account: str | None, vat_account: str | None) -> dict[str, Any]:
  """The choice a line waits for, asked while the payout waits for a person or still waits to be booked. The planner records the
  account it found on each line at a booking attempt, and before the first attempt the view plans it, so a line entered into the
  voucher with no account is one a person must place, with their first click.

  needsAccount: 'vat' takes 2641 or 6062 (SETTLEMENT_VAT_CHOICES), 'any' an account of the chart; None when the ledger placed the line.
  needsVatAccount: the fee line's own VAT needs 2641 or 6062 (the payout has no VAT line of its own)."""
  if not ask or not line_is_booked(line["kind"], line["in_payout"]) or line["kind"] not in _CHOOSABLE_KINDS:
    return {"needsAccount": None, "needsVatAccount": False}
  placeable = "vat" if line["kind"] == "agency_fee_vat" else "any"
  return {
    "needsAccount": None if account else placeable,
    "needsVatAccount": line["kind"] in VAT_CARRYING_KINDS and line["tax_amount"] != 0 and not has_vat_line and not vat_account,
  }


def _line_item(line: Row, planned: SettlementLineAccounts | None, *, ask: bool, has_vat_line: bool) -> dict[str, Any]:
  account = line["account_number"] or (planned.account if planned else None)
  vat_account = line["vat_account_number"] or (planned.vat_account if planned else None)
  return {
    "position": line["position"],
    "kind": line["kind"],
    "inPayout": line["in_payout"],
    "recipient": line["recipient"],
    "amount": line["amount"],
    "taxAmount": line["tax_amount"],
    "caseId": line["case_id"],
    "invoiceId": line["invoice_id"],
    "originalInvoiceIds": line["original_invoice_ids"],
    "providerType": line["provider_type"],
    "accountNumber": account,
    "vatAccountNumber": vat_account,
    "chosenByPerson": line["account_chosen_by"] is not None,
    "booked": line["booked"],
    # 'credit': adds to the payout (paid to the company); 'debit': deducted from it; None: never booked.
    "direction": line_direction(line["kind"], line["recipient"]) if line_is_booked(line["kind"], line["in_payout"]) else None,
    **_line_choice(line, ask=ask, has_vat_line=has_vat_line, account=account, vat_account=vat_account),
  }


def _voucher_preview(plan: SettlementPlan | None) -> list[dict[str, Any]] | None:
  """The voucher booking the payout would post now, while the ledger can place every line."""
  if not isinstance(plan, SettlementVoucher):
    return None
  return [
    {"accountNumber": line["account_number"], "debit": round_ore(line["debit_amount"]), "credit": round_ore(line["credit_amount"])} for line in plan.lines
  ]


def _voucher_draft(plan: SettlementPlan | None) -> list[dict[str, Any]] | None:
  """The voucher for the person to see before booking, also while it waits only for their account choices: each row's account, or the
  line and field whose choice fills it. None while anything else holds the payout. The staged operations read the preview."""
  if plan is None:
    return None
  if isinstance(plan, SettlementVoucher):
    return [{**row, "waitsFor": None} for row in _voucher_preview(plan) or []]
  if plan.draft is None:
    return None
  return [
    {
      "accountNumber": row.account,
      "waitsFor": {"position": row.waits_for.position, "field": row.waits_for.field} if row.waits_for else None,
      "debit": round_ore(row.debit),
      "credit": round_ore(row.credit),
    }
    for row in plan.draft
  ]


async def load_settlement_detail(session: AsyncSession, company_id: Any, settlement_id: str) -> dict[str, Any] | None:
  """loadSettlementDetail: one payout with its lines, or None when the company has no such payout."""
  company = str(company_id)
  row = await load_settlement(session, company, settlement_id)
  if row is None:
    return None
  lines = await load_settlement_lines(session, company, settlement_id)
  waiting = row["status"] == "needs_mapping"
  duplicate = await find_hand_booked_payout(session, row) if waiting and row["needs_mapping_reason"] == "possible_duplicate" else None
  vouchers = await _load_voucher_numbers(session, company, [row["journal_entry_id"], duplicate])
  # Accounts are recorded on the lines at the first booking attempt; until then show where the booking would put them.
  plan = await preview_settlement_voucher(session, company, settlement_id) if waiting or row["status"] == "received" else None
  planned = {accounts.position: accounts for accounts in plan.line_accounts} if plan else {}
  has_vat_line = any(line["kind"] == "agency_fee_vat" and line_is_booked(line["kind"], line["in_payout"]) for line in lines)
  return {
    **_settlement_item(row, vouchers),
    "settlementDate": row["settlement_date"],
    "providerStatusOk": row["provider_status_ok"],
    "documentAttachmentId": row["document_attachment_id"],
    # For a possible duplicate: the voucher a bank row of the payout already sits on.
    "duplicateOf": {"journalEntryId": duplicate, "voucher": vouchers.get(duplicate)} if duplicate else None,
    "lines": [_line_item(line, planned.get(line["position"]), ask=waiting or plan is not None, has_vat_line=has_vat_line) for line in lines],
    "voucherPreview": _voucher_preview(plan),
    "voucherDraft": _voucher_draft(plan),
  }


def validate_settlement_line_choices(status: str, lines: Sequence[Row], choices: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  """validateSettlementLineChoices: check a person's account choices against the payout's lines without writing: `{ok: True, patches:
  [{id, position, account, vatAccount}]}` to record, or the first refusal. Shared by the booking route and the staged booking's dry run."""
  if status not in SETTLEMENT_STATUSES_TO_BOOK:
    return {"ok": False, "code": "COLLECTION_SETTLEMENT_NOT_BOOKABLE"}
  by_position = {line["position"]: line for line in lines}
  patches: list[dict[str, Any]] = []
  for choice in choices:
    line = by_position.get(choice["position"])
    account, vat_account = choice.get("accountNumber"), choice.get("vatAccountNumber")
    if line is None or not _takes_choice(line, account, vat_account):
      return {"ok": False, "code": "COLLECTION_SETTLEMENT_LINE_INVALID", "position": choice["position"]}
    patches.append(
      {
        "id": line["id"],
        "position": line["position"],
        "account": line["account_number"] if account is None else account,
        "vatAccount": line["vat_account_number"] if vat_account is None else vat_account,
      }
    )
  return {"ok": True, "patches": patches}


def _takes_choice(line: Row, account: str | None, vat_account: str | None) -> bool:
  if line["kind"] not in _CHOOSABLE_KINDS or not line["in_payout"]:
    return False
  if account is not None and (not is_account_number(account) or (line["kind"] == "agency_fee_vat" and account not in SETTLEMENT_VAT_CHOICES)):
    return False
  return vat_account is None or (line["kind"] in VAT_CARRYING_KINDS and vat_account in SETTLEMENT_VAT_CHOICES)


async def choose_settlement_line_accounts(
  session: AsyncSession, company_id: Any, settlement_id: str, user_id: Any, choices: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
  """chooseSettlementLineAccounts: record a person's account ({position, accountNumber?, vatAccountNumber?}) for payout lines the ledger
  could not place (an unknown line, VAT the ledger does not deduct on its own). The VAT on the provider's fees takes 2641 or 6062 only;
  principal lines always book to the clearing account and lines outside the payout are never booked, so neither takes a choice.
  `{ok: True, changed}` or `{ok: False, code, position?}`."""
  company = str(company_id)
  settlement = await load_settlement(session, company, settlement_id)
  if settlement is None:
    return {"ok": False, "code": "COLLECTION_SETTLEMENT_NOT_FOUND"}
  checked = validate_settlement_line_choices(settlement["status"], await load_settlement_lines(session, company, settlement_id), choices)
  if not checked["ok"]:
    return checked
  for patch in checked["patches"]:
    await update_rows(
      session,
      CollectionSettlementLine,
      {"account_number": patch["account"], "vat_account_number": patch["vatAccount"], "account_chosen_by": str(user_id)},
      _LINES.c.company_id == company,
      _LINES.c.id == patch["id"],
    )
  return {"ok": True, "changed": len(checked["patches"])}
