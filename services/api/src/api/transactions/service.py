"""Banking services. Stubs for the parts other modules need before banking is ported (PLAN 4.10)."""

from datetime import date, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.transactions import inbox_underlag, unbooked, underlag_read
from api.transactions.is_booked import has_bank_line_junction_row as has_bank_line_junction_row
from api.transactions.link_journal_entry import has_live_journal_entry_link as has_live_journal_entry_link
from api.transactions.payments.swish import is_valid_swish as is_valid_swish
from api.transactions.payments.swish import normalise_swish as normalise_swish


async def ingest_transactions(session: Any, company_id: Any, user_id: Any, raw: list[dict[str, Any]], options: dict[str, Any] | None = None) -> dict[str, Any]:
  """The shared transaction ingestion pipeline (dedupe, insert, suggest matches, auto-categorize in development):
  an IngestResult `{imported, duplicates, reconciled, auto_categorized, auto_matched_invoices, errors,
  transaction_ids, first_error?, shadow_*}` (api.transactions.ingest, banking.api.08)."""
  from api.transactions import ingest  # ingest reaches the bookkeeping engine, which imports this module

  return dict(await ingest.ingest_transactions(session, company_id, user_id, raw, options))


async def bulk_book_transactions(
  session: Any, tx_ids: list[Any], existing_journal_entry_id: Any | None, new_entry: Any | None, company_id: Any, user_id: Any | None = None
) -> dict[str, Any]:
  """The `bulk_book_transactions(p_tx_ids, p_existing_journal_entry_id, p_new_entry, p_company_id, p_user_id)` RPC
  (db_objects: banking, python_service): book a selection of bank transactions on one samlingsverifikat, either a new
  one from `new_entry` ({description, lines: [{account_number, debit_amount, credit_amount, currency, dimensions?}]})
  or an existing posted one. Returns the RPC's jsonb `{ok, code?, details?, mode?, journal_entry_id?,
  linked_tx_count?, tx_sum?}` (codes such as BULK_BOOK_INVALID_DIMENSIONS, BULK_BOOK_MIXED_CURRENCY and
  BULK_BOOK_FOREIGN_CURRENCY). The acting user is the session's (auth.uid()), else `user_id`. Ported by banking.api.02
  (api.transactions.bulk_book): a RAISE of the function rolls the call back and raises."""
  from api.transactions.bulk_book import bulk_book_transactions_rpc  # the engine imports this module

  return await bulk_book_transactions_rpc(session, tx_ids, existing_journal_entry_id, new_entry, company_id, user_id)


def read_underlag_facts(extracted: Any) -> dict[str, Any] | None:
  """src/lib/transactions/underlag-read.ts readUnderlagFacts: the facts a booking needs off a document's extraction
  (supplier, totals, moms and its rate), None for no extraction (api.transactions.underlag_read, ported early by
  banking.api.02)."""
  facts = underlag_read.read_underlag_facts(extracted)
  return dict(facts) if facts is not None else None


async def resolve_booked_journal_entry_ids(session: Any, company_id: Any, tx_ids: list[str]) -> dict[str, str]:
  """src/lib/transactions/inbox-underlag.ts resolveBookedJournalEntryIds: transaction id -> the verifikat it is booked
  on (its journal_entry_id, else a verifikat linked through its voucher), for the booked ones only; a failed read logs
  and answers what it had (api.transactions.inbox_underlag, ported early by banking.api.01)."""
  return await inbox_underlag.resolve_booked_journal_entry_ids(session, company_id, tx_ids)


async def resolve_underlag_anchoring(session: Any, company_id: Any, items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
  """src/lib/transactions/inbox-underlag.ts resolveUnderlagAnchoring: inbox item id -> `{status, document_journal_entry_id}`
  (status 'anchored' | 'unlinked' | 'unlinked_locked' | 'anchored_elsewhere') for items `{id, document_id,
  journalEntryId}`: whether the item's document reached the verifikat its transaction was booked on (#1548)
  (api.transactions.inbox_underlag)."""
  return dict(await inbox_underlag.resolve_underlag_anchoring(session, company_id, items))


async def complete_inbox_items_for_booked_transaction(session: Any, company_id: Any, tx_id: str) -> str | None:
  """src/lib/transactions/inbox-underlag.ts completeInboxItemsForBookedTransaction (without `opts`): when the
  transaction is already booked, complete its matched inbox items against the anchoring verifikat (underlag link and
  consumed stamp), best-effort; the verifikat's id, or None when the transaction is not booked
  (api.transactions.inbox_underlag)."""
  return await inbox_underlag.complete_inbox_items_for_booked_transaction(session, company_id, tx_id)


async def transactions_without_documents(session: Any, company_id: Any, since: date | None = None, limit: int = 20, offset: int = 0) -> dict[str, Any]:
  """The `transactions_without_documents(p_company_id, p_since, p_limit, p_offset)` RPC (db_objects: banking,
  python_service): the bank-driven rows of the missing-underlag set, `{ok, total_count, transactions: [{id,
  transaction_id, journal_entry_id, cash_account_id, cash_account_ledger, ...}]}`. Its predicate is
  verifikat_without_documents' (posted, needs-doc source type, no current document_attachments row, no
  journal_entry_no_doc_required waiver, no supplier-invoice reference carrying an anchored retained document), so its
  rows are a strict subset of that surface. A NULL company answers an empty ok result (api.transactions.without_documents,
  ported at the banking gate)."""
  from api.transactions.without_documents import transactions_without_documents as port

  return dict(await port(session, company_id, since, limit, offset))


async def count_unbooked_bank_transactions(session: Any, company_id: Any, *, from_date: str | None = None, to_date: str | None = None) -> dict[str, int]:
  """src/lib/transactions/unbooked.ts countUnbookedBankTransactions: the company's bank transactions (inside the
  inclusive date range on transactions.date) that still owe a verifikation, as {total, untriaged, business_unbooked}.
  untriaged: is_business IS NULL and not is_ignored; business_unbooked: is_business true, not ignored, and anchored to
  no verifikat (journal_entry_id, transaction_voucher_links, invoice_payments, supplier_invoice_payments). Raises on
  any query failure, so a caller can fail closed (api.transactions.unbooked, banking.api.09)."""
  return dict(await unbooked.count_unbooked_bank_transactions(session, company_id, from_date=from_date, to_date=to_date))


async def release_reversed_entry_transactions(session: Any, company_id: Any, entry_id: Any) -> dict[str, int]:
  """The `release_reversed_entry_transactions(p_company_id, p_entry_id)` RPC (db_objects: banking, python_service;
  ported by banking.api.02), storno helper #2061: in one statement, reset the bank rows whose pointer names the
  reversed verifikat (journal_entry_id, is_business, category, reconciliation_method) and drop those rows'
  transaction_voucher_links to OTHER verifikat (a residual booking's supplementary anchor). Links to the reversed
  entry itself are left for the engine's junction cleanup. {released, dropped}."""
  row = (
    await session.execute(
      text("""
        WITH released AS (
          UPDATE transactions
             SET journal_entry_id = NULL, is_business = NULL, category = NULL, reconciliation_method = NULL
           WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:e AS uuid)
           RETURNING id
        ),
        dropped AS (
          DELETE FROM transaction_voucher_links l
           WHERE l.company_id = CAST(:c AS uuid) AND l.journal_entry_id <> CAST(:e AS uuid) AND l.transaction_id IN (SELECT id FROM released)
           RETURNING l.id
        )
        SELECT (SELECT count(*) FROM released) AS released, (SELECT count(*) FROM dropped) AS dropped
      """),
      {"c": str(company_id), "e": str(entry_id)},
    )
  ).one()
  return {"released": int(row.released), "dropped": int(row.dropped)}


# src/lib/bank-feed/switch-campaign.ts and switch-notifications.ts: the Enable Banking to Open Payments switch campaign
# (banking.api.12). Stubs (PLAN 4.10) for tenancy.delta.01: the byrå client list's Bankkoppling column and POST
# /clients/bank-switch/remind. A CompanySwitchState is a dict {state ('done' | 'pending' | 'uncovered'), pending,
# uncovered ([{connection_id, bank_name}]), open_payments, deadline, days_left, passed, urgent}.


def switch_campaign() -> dict[str, Any]:
  """switchCampaign: the campaign as the environment declares it (OPENPAYMENTS_SWITCH_DEADLINE): {on: True,
  deadline: 'yyyy-MM-dd'} or {on: False, deadline: None}."""
  raise PortStub("src/lib/bank-feed/switch-campaign.ts:switchCampaign")


def switch_mails_enabled() -> bool:
  """switchMailsEnabled: OPENPAYMENTS_SWITCH_MAILS is 'true'."""
  raise PortStub("src/lib/bank-feed/switch-campaign.ts:switchMailsEnabled")


def switch_days_left(deadline: str, now: datetime | None = None) -> int:
  """switchDaysLeft: whole Swedish calendar days from today to the deadline; 0 on the day, negative after."""
  raise PortStub("src/lib/bank-feed/switch-campaign.ts:switchDaysLeft")


async def switch_states_for_companies(session: AsyncSession, company_ids: list[str] | None, *, now: datetime | None = None) -> dict[str, dict[str, Any]]:
  """switchStatesForCompanies: each company's CompanySwitchState (empty while the campaign is off); a company the
  door does not admit is left out, a listed company without live bank rows is 'done' with nothing to switch."""
  raise PortStub("src/lib/bank-feed/switch-campaign.ts:switchStatesForCompanies")


async def send_byra_nudge(session: AsyncSession, *, company_id: str, state: dict[str, Any] | None, now: datetime | None = None) -> dict[str, Any]:
  """sendByraNudge: a byrå's "Be kunden koppla" for one client, mailed to its owners and admins and logged as
  byra_nudge, refused inside the seven-day cooldown: {outcome ('sent' | 'no_recipient' | 'not_configured' | 'failed' |
  'recently_sent' | 'not_pending'), recipients, last_sent_at}."""
  raise PortStub("src/lib/bank-feed/switch-notifications.ts:sendByraNudge")


OPEN_PAYMENTS_AGGREGATOR = "open_payments"
"""src/lib/bank-sync/aggregator.ts OPEN_PAYMENTS_AGGREGATOR (bank_connections.aggregator). An owner value copied for
events.api.03 (RULINGS 1), pinned by tests/events/test_handlers.py."""


async def disconnect_bank_feed_connection(session: Any, company_id: str, user_id: str, connection_id: str) -> dict[str, Any]:
  """src/lib/bank-feed/service.ts disconnectBankFeedConnection (ctx = {supabase, companyId, userId, log}): the
  disconnect a person makes (local disconnect, consent ended at the bank, an unended consent named for the daily
  retry). Answers the OperationOutcome `{ok: True, data}` or `{ok: False, code}`. Stub (PLAN 4.10), needed by
  events.api.03 (the deleted-company-bank-feeds consumer of company.deleted)."""
  from api.common.port_stub import PortStub

  raise PortStub("src/lib/bank-feed/service.ts:disconnectBankFeedConnection")


async def finalize_open_payments_consent(
  session: Any,
  company_id: str,
  user_id: str,
  connection_id: str,
  consent_id: str,
  consent_expires: str | None,
  accounts: list[dict[str, Any]],
) -> dict[str, Any]:
  """The finalize_open_payments_consent RPC (20261012120000, db_objects module platform, python_service), called only
  by src/lib/bank-feed/service.ts (banking.api.12) once Open Payments has granted a consent: stores the accounts on the
  connection, supersedes older rows of the same bank and answers the receipt `{already_finalized?, accounts?,
  superseded?: [{id, session_id}]}`. Stub (PLAN 4.10) placed in its caller's module (platform.tests.05's rule); the
  platform module gate tracks its db_objects row on it."""
  from api.common.port_stub import PortStub

  raise PortStub("supabase/migrations/20261012120000_open_payments_bank_feed.sql:finalize_open_payments_consent")


async def stamp_inbox_items_for_linked_document(
  session: AsyncSession, company_id: Any, document_id: str, journal_entry_id: str, *, expect_inbox_item: bool = True
) -> None:
  """Every not-yet-handled inbox item carrying the document gets the verifikat it was linked to (port of
  stampInboxItemsForLinkedDocument, src/lib/transactions/inbox-underlag.ts, new upstream in f55bc8614). Behaving stub
  (PLAN 4.10) placed by documents.delta.01 for POST /documents/{id}/link until banking's delta of inbox-underlag.ts
  lands. Best effort: the link is committed and is the legally relevant write, so a failure only logs."""
  import structlog

  log = structlog.get_logger("transactions/inbox-underlag")
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text("""
            UPDATE invoice_inbox_items SET created_journal_entry_id = CAST(CAST(:je AS text) AS uuid)
            WHERE document_id = CAST(CAST(:d AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)
              AND created_journal_entry_id IS NULL AND created_supplier_invoice_id IS NULL
            RETURNING id
          """),
          {"je": journal_entry_id, "d": document_id, "c": str(company_id)},
        )
      ).all()
  except Exception as err:
    log.warning(
      "Failed to mark inbox item handled after document link (link still committed)",
      documentId=document_id,
      journalEntryId=journal_entry_id,
      error=str(err),
    )
    return
  if not rows and expect_inbox_item:
    log.warning(
      "No inbox item stamped after document link: document has no inbox row or it was already claimed",
      documentId=document_id,
      journalEntryId=journal_entry_id,
    )


async def stamp_new_inbox_item_if_document_linked(session: AsyncSession, company_id: Any, document_id: str) -> str | None:
  """stampNewInboxItemIfDocumentLinked (src/lib/transactions/inbox-underlag.ts, new upstream in f55bc8614): an inbox item
  filed for a document a verifikat already holds is booked at birth; answers that verifikat. Behaving stub (PLAN 4.10)
  placed by purchasing.delta.06 for the inbox upload until banking's delta of inbox-underlag.ts lands."""
  import structlog

  from api.documents import repository

  read = await repository.fetch(
    session,
    "SELECT journal_entry_id FROM document_attachments WHERE id = CAST(CAST(:d AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)",
    {"d": document_id, "c": str(company_id)},
  )
  if read.error is not None:
    structlog.get_logger("transactions/inbox-underlag").warning(
      "Failed to read document link after inbox item insert", documentId=document_id, error=read.error.get("message")
    )
    return None
  journal_entry_id = read.first.get("journal_entry_id") if read.first is not None else None
  if not journal_entry_id:
    return None
  await stamp_inbox_items_for_linked_document(session, company_id, document_id, str(journal_entry_id))
  return str(journal_entry_id)


async def locked_journal_entry_ids(session: AsyncSession, company_id: Any, entry_ids: list[str]) -> set[str]:
  """lockedJournalEntryIds (src/lib/transactions/inbox-underlag.ts, exported upstream in f55bc8614): which verifikat sit
  in a closed or locked fiscal period; an empty set on a read error."""
  from api.transactions import inbox_underlag

  return await inbox_underlag._resolve_locked_journal_entry_ids(session, company_id, entry_ids)
