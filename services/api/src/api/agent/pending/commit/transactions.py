"""The approvals of bank rows: booking, ignoring, creating and un-booking them (from src/lib/pending-operations/commit.ts)."""

import math
import re
from typing import Any

from api.agent.pending.commit.results import (
  Approval,
  ExecutorResult,
  exchange_rate_retry_later,
  fail_unless_bookkeeping_error,
  in_savepoint,
  log,
  message_sv,
  parse_staged,
  registry_refusal,
)
from api.agent.pending.schemas.ignore_transaction import IgnoreTransactionParamsSchema
from api.bookkeeping import posting_port
from api.bookkeeping.bank_line_business_events import bank_line_storno_business_event
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.vat_entries import is_reverse_charge_kind
from api.cash_accounts.card_ledger import is_card_ledger_account
from api.cash_accounts.load_card_ledgers import find_card_cash_account
from api.cash_accounts.service import (
  CashAccountServiceError,
  ensure_manual_cash_account,
  is_cash_account_currency_mismatch,
  is_cash_account_disabled_payee,
  resolve_default_cash_account,
)
from api.common.api_schemas.banking import BulkBookInboxSchema
from api.common.dates import today_iso_stockholm
from api.common.invariants.account_number import ACCOUNT_NUMBER_RE
from api.common.invariants.iso_date import is_sane_date_string
from api.common.js_error import is_number
from api.common.js_json import js_to_number
from api.common.zod import js_trim, safe_parse, zod_output
from api.currency.riksbanken import fetch_exchange_rate, is_exchange_rate_temporarily_unavailable
from api.dimensions.resolver import coerce_dimensions_bag
from api.money import to_double
from api.reconciliation import db
from api.reconciliation.actions import set_item_ignored
from api.reconciliation.schemas import SKATTEKONTO_ACCOUNT_KEY
from api.skatteverket.skattekonto_link import SkattekontoLinkError
from api.transactions.bulk_ignore import BulkIgnoreSelection, apply_bulk_ignore
from api.transactions.categorize_core import bulk_book_matched_inbox_items, categorize_matched_transaction
from api.transactions.ignore import set_transaction_ignored
from api.transactions.ingest import ingest_transactions
from api.vat.reverse_charge_box import is_reverse_charge_box_param


def _restage(what: str) -> ExecutorResult:
  return {"error": f"{what}. Avvisa operationen och stagea om kategoriseringen.", "status": 400}


async def commit_categorize_transaction(approval: Approval) -> ExecutorResult:
  """Booking, the duplicate guard, the VAT mapping and the underlag all live in the shared core (api.transactions.categorize_core). A present but
  malformed account, kind or box fails here instead of degrading to a default: the approver saw a preview with the staged one."""
  params = approval.params
  account_override = params.get("account_override")
  if account_override is not None and not (isinstance(account_override, str) and re.search(ACCOUNT_NUMBER_RE, account_override)):
    return _restage("Ogiltigt account_override i den stagade operationen (förväntade 4 siffror)")
  kind = params.get("reverse_charge_kind")
  if kind is not None and not is_reverse_charge_kind(kind):
    return _restage("Ogiltig reverse_charge_kind i den stagade operationen")
  # Whether the caller named that box at staging or it was read off the underlag: a named box is held against the cost account's own ruta.
  box_param = params.get("reverse_charge_box_param")
  if box_param is not None and not is_reverse_charge_box_param(box_param):
    return _restage("Ogiltig reverse_charge_box_param i den stagade operationen")

  notes, vat_amount, proposal_id = params.get("notes"), params.get("vat_amount"), params.get("proposal_id")
  expected = (approval.duplicate_review or {}).get("expected_journal_entry_id")
  result = await categorize_matched_transaction(
    approval.session,
    approval.user_id,
    approval.company_id,
    params["transaction_id"],
    {
      "category": params["category"],
      "vatTreatment": params.get("vat_treatment"),
      "reverseChargeKind": kind,
      **({"reverseChargeBoxParam": box_param} if box_param else {}),
      # The underlag's actual VAT, staged when it differs from rate x amount (dricks, say).
      "vatAmount": vat_amount if is_number(vat_amount) else None,
      # What an external auditor needs on a representation verifikat: deltagare and syfte.
      "notes": notes if isinstance(notes, str) and js_trim(notes) else None,
      "allowDuplicate": params.get("allow_duplicate") is True,
      # The approver saw the foreign-VAT note the staging put on the proposal.
      "confirmForeignSellerVat": params.get("confirm_foreign_seller_vat") is True,
      **({"expectedDuplicateJournalEntryId": expected} if expected else {}),
      "dimensions": coerce_dimensions_bag(params.get("dimensions")),
      "accountOverride": account_override,
      # The suggestion the agent booked from, for suggestion_log only.
      "proposalId": proposal_id if isinstance(proposal_id, str) and proposal_id else None,
    },
  )
  return dict(result)  # type: ignore[return-value]


async def _ignore_skattekonto_row(approval: Approval, row_id: str, ignored: bool) -> ExecutorResult:
  """The function the Avstämning page calls (crm#1178), so the doors refuse the same rows."""
  try:
    result = await set_item_ignored(approval.session, approval.company_id, SKATTEKONTO_ACCOUNT_KEY, row_id, ignored)
  except SkattekontoLinkError as err:
    if err.code == "TRANSACTION_NOT_FOUND":
      return {"error": err.message, "errorCode": "NOT_FOUND", "status": 404}
    if err.code == "ALREADY_BOOKED":
      return {"error": err.message, "errorCode": "TX_IGNORE_ALREADY_BOOKED", "status": 409}
    raise
  if not result:
    return {"error": "Skattekontot finns inte för företaget.", "status": 404}
  return {"data": {"skattekonto_transaction_id": result["external_id"], "is_ignored": result["is_ignored"]}}


async def commit_ignore_transaction(approval: Approval) -> ExecutorResult:
  parsed, refused = parse_staged(IgnoreTransactionParamsSchema, approval.params, code=None, root="")
  if refused:
    return refused
  if parsed.skattekonto_transaction_id:
    return await _ignore_skattekonto_row(approval, parsed.skattekonto_transaction_id, parsed.ignored)
  # The pinned ids, read again under the selection they were staged from: a row booked or linked since is skipped.
  if parsed.transaction_ids:
    selection = BulkIgnoreSelection(cash_account_id=parsed.cash_account_id, before_date=parsed.before_date, ignored=parsed.ignored)
    changed = await apply_bulk_ignore(approval.session, approval.company_id, selection, parsed.transaction_ids)
    return {"data": {"is_ignored": parsed.ignored, "changed_count": changed["changed"], "skipped_count": changed["skipped"]}}

  outcome = await set_transaction_ignored(approval.session, approval.company_id, parsed.transaction_id, parsed.ignored, user_id=approval.user_id)
  if not outcome.ok:
    return {"error": message_sv(outcome.code, "Transaktionen kunde inte ignoreras."), "errorCode": outcome.code, "status": outcome.status}
  return {"data": {"transaction_id": outcome.transaction_id, "is_ignored": outcome.is_ignored, "changed": outcome.changed}}


def _js_number(value: Any) -> float:
  """`Number(value)`."""
  if value is None:
    return 0.0
  if isinstance(value, str):
    return js_to_number(value)
  return to_double(value) if is_number(value) else math.nan


async def _card_for(approval: Approval, ledger_account: str, currency: str) -> tuple[dict[str, Any] | None, ExecutorResult | None]:
  """A company card is never created here: it is added under Konton, by an owner or an administrator."""
  card = await find_card_cash_account(approval.session, approval.company_id, ledger_account)
  if card is None:
    return None, {
      "error": f"ledger_account {ledger_account} is not a company card of this company: add the card under Konton first",
      "status": 400,
    }
  if card["currency"].upper() != currency.upper():
    return None, {"error": f"The company card on {ledger_account} is billed in {card['currency']}, not {currency}", "status": 400}
  return card, None


async def _rate_refusal(approval: Approval, currency: str, day: str) -> ExecutorResult | None:
  """A foreign row must carry its SEK value from the moment it lands (ML 8 kap 21-23 §), at the rate of its OWN date. Refused rather than
  stored without one: the approver is present, and booking would refuse the row anyway. Before any kassakonto is created, so a refusal leaves
  none behind."""
  rate_info = None
  if is_sane_date_string(day):
    try:
      async with approval.session.begin_nested():
        rate_info = await fetch_exchange_rate(currency, day, approval.session)
    except Exception:
      # No rate, and never a reason to invent one.
      rate_info = None
  if rate_info is not None and rate_info["rate"] > 0:
    return None
  # The rate exists, it just could not be fetched right now.
  if is_exchange_rate_temporarily_unavailable(currency):
    return exchange_rate_retry_later()
  return {
    "error": f"Transaktionen är i {currency} men ingen växelkurs kunde hämtas för {day}. "
    + f"Utan kurs skulle raden bokföras som om 1 {currency} = 1 SEK. "
    + "Försök igen när kursen finns publicerad, eller registrera beloppet i kronor.",
    "status": 400,
  }


def _currency_mismatch(err: CashAccountServiceError) -> ExecutorResult:
  """The proposal names an account in another currency, so the same approval can never go through: a 409 closes it as one to stage again."""
  details = err.details
  ledger, account_currency, currency = details["ledger_account"], details["account_currency"], details["currency"]
  refusal = registry_refusal("CASH_ACCOUNT_CURRENCY_MISMATCH", status=409, data=dict(details))
  refusal["error"] = (
    f"Bankkontot på {ledger} är i {account_currency}, men transaktionen är i {currency}. "
    + f"Ett bankkonto har bara en valuta, så inget sparades. Lägg transaktionen på ett bankkonto i {currency}."
  )
  return refusal


def _disabled_payee(ledger_account: str) -> ExecutorResult:
  """A turned-off bank account marked to be printed on invoices, which rows never turn back on. What is wrong lies outside the proposal, so the
  app's single approval keeps it pending (fixable_refusals); every other door closes it."""
  refusal = registry_refusal("CASH_ACCOUNT_DISABLED_PAYEE", status=409, data={"ledger_account": ledger_account})
  refusal["error"] = (
    f"Bankkontot på {ledger_account} är avstängt och markerat att visas på fakturor, så transaktionen sparades inte. "
    + "En ägare eller administratör behöver aktivera det under Inställningar → Bokföring (då visas det på fakturor igen) "
    + "eller dölja det på fakturor under Inställningar → Försäljning → Fakturor."
  )
  return refusal


async def commit_create_transaction(approval: Approval) -> ExecutorResult:
  """An approved gnubok_create_transactions row, stored through the pipeline every other door that stores a bank row runs (ingest_transactions),
  so it is deduplicated against what a feed or an import already stored. A row staged without an external_id is stored under
  `mcp:<operation id>`."""
  session, company_id, params = approval.session, approval.company_id, approval.params
  day, amount = params.get("date"), _js_number(params.get("amount")) if "amount" in params else math.nan
  description = params.get("description") or ""
  currency = params.get("currency") or "SEK"
  ledger_account = params.get("ledger_account") or None
  connection_id = params.get("bank_connection_id") or None
  if not day or not js_trim(description) or not math.isfinite(amount):
    return {"error": "date, description, and amount are required", "status": 400}

  is_card = bool(ledger_account) and is_card_ledger_account(ledger_account)
  if ledger_account and not is_card and not re.fullmatch(r"19[0-9]{2}", ledger_account):
    return {"error": "ledger_account must be a BAS 19xx cash account or a company card account", "status": 400}
  card = None
  if ledger_account and is_card:
    card, refused = await _card_for(approval, ledger_account, currency)
    if refused:
      return refused
  if currency != "SEK" and (refused := await _rate_refusal(approval, currency, day)):
    return refused

  # The row is bound to an account, so reconciliation and voucher matching find the real one instead of falling back to 1930 (issue #1016):
  # the one named, else the company's default in that currency (crm#1171).
  cash_account: dict[str, Any] | None
  if card and ledger_account:
    cash_account = {"id": card["id"], "ledger_account": ledger_account}
  elif ledger_account:
    try:
      cash_account = {"id": await ensure_manual_cash_account(session, company_id, ledger_account, currency), "ledger_account": ledger_account}
    except CashAccountServiceError as err:
      if is_cash_account_currency_mismatch(err):
        return _currency_mismatch(err)
      if is_cash_account_disabled_payee(err):
        return _disabled_payee(ledger_account)
      raise
  else:
    cash_account = await resolve_default_cash_account(session, company_id, currency, connection_id)  # type: ignore[assignment]

  # Auto-categorization stays off: the agent books the row itself, as the staging promised.
  result = await ingest_transactions(
    session,
    company_id,
    approval.user_id,
    [
      {
        "date": day,
        "description": js_trim(description),
        "amount": amount,
        "currency": currency,
        "external_id": params.get("external_id") or f"mcp:{approval.id}",
        "import_source": "mcp",
        "bank_connection_id": connection_id,
      }
    ],
    {**({"settlementAccount": cash_account["ledger_account"]} if cash_account else {}), "skipAutoCategorization": True},
  )
  if result["transaction_ids"]:
    return {"data": {"transaction_id": result["transaction_ids"][0], "cash_account_id": cash_account["id"] if cash_account else None}}

  skipped = (result.get("skipped") or [None])[0]
  if skipped:
    # The movement is already stored: a second row would invite a second booking.
    matched_id, matched_external = skipped.get("matched_transaction_id"), skipped.get("matched_external_id")
    named = matched_id if matched_id is not None else matched_external
    refusal = registry_refusal(
      "TX_CREATE_DUPLICATE",
      status=409,
      fallback="Transaktionen finns redan.",
      data={"reason": skipped["reason"], "matched_transaction_id": matched_id, "matched_external_id": matched_external},
    )
    if named:
      refusal["error"] += f" Befintlig transaktion: {named}."
    return refusal
  first_error = result.get("first_error")
  return {"error": first_error["message"] if first_error else "The transaction could not be stored.", "status": 500}


async def commit_uncategorize_transaction(approval: Approval) -> ExecutorResult:
  """The storno of the row's verifikat, and the row open again."""
  session, company_id, params = approval.session, approval.company_id, approval.params
  tx_id, entry_id = params.get("transaction_id"), params.get("journal_entry_id")
  if not tx_id or not entry_id:
    return {"error": "transaction_id and journal_entry_id are required", "status": 400}
  try:
    await in_savepoint(
      approval,
      posting_port.reverse_journal_entry(
        session,
        company_id,
        approval.user_id,
        entry_id=entry_id,
        event=lambda: bank_line_storno_business_event(tx_id, today_iso_stockholm(), link_basis_columns("user_created")),
      ),
    )
  except Exception as err:
    return fail_unless_bookkeeping_error(err, "Reversal failed", 500)

  async def reset() -> None:
    await db.execute(
      session,
      """
      UPDATE transactions SET is_business = NULL, category = NULL, journal_entry_id = NULL
       WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
      """,
      {"id": tx_id, "c": company_id},
    )

  _, error = await db.attempt(session, reset)
  if error is not None:
    return {"error": "Failed to reset transaction", "status": 500}
  return {"data": {"transaction_id": tx_id, "reversed_journal_entry_id": entry_id}}


async def commit_bulk_book_inbox_items(approval: Approval) -> ExecutorResult:
  parsed = safe_parse(BulkBookInboxSchema, approval.params)
  if not parsed.success:
    return {"error": f"Invalid bulk_book_inbox_items params: {parsed.error}", "status": 400}
  input_ = zod_output(parsed.data)
  result = await bulk_book_matched_inbox_items(approval.session, approval.user_id, approval.company_id, input_)
  booked, skipped = result["booked"], result["skipped"]
  log.info(
    "bulk_book_inbox_items committed",
    companyId=str(approval.company_id),
    operationType="bulk_book_inbox_items",
    requested=len(input_["item_ids"]),
    bookedCount=len(booked),
    skippedCount=len(skipped),
  )
  return {"data": {"booked_count": len(booked), "skipped_count": len(skipped), "booked": booked, "skipped": skipped}}
