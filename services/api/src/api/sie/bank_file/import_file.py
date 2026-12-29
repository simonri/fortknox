"""Importing a bank file as one service, the same effects from every door (port of src/lib/import/bank-file/import-file.ts):
the dashboard's /import/bank-file/execute, which sends the rows it parsed and previewed, and v1's POST /imports/bank,
which receives the file itself.

- The rows bind to the ledger decided for them, or to the cash account the file names (crm#1204): elsewhere the dedup
  account guard rightly sees another account, and every row the bank feed already holds comes in again.
- A file covering a period a completed SIE import booked is matched against the imported verifikat, never auto-booked:
  CSV is the only way a migrator gets deep history (PSD2 windows stop at about 90 days). The sweep after it links what
  it can and leaves the rest as suggestions.
- An import where every row failed reads failed, with the reason on the record, and gets no arrival. Rows the parser
  could not read stay on the record too: a lost bank row is a hole in the books.
- transaction.synced fires for the rows that entered.

Nothing here books anything: rows land in `transactions`, the underlag for a verifikation.
"""

import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from api.accounts.ops import attempt, db_message
from api.bookkeeping.bank_leg import is_cash_ledger
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL
from api.cash_accounts import file_account, load_card_ledgers
from api.cash_accounts import service as cash_accounts
from api.cash_accounts.card_ledger import is_card_ledger_account
from api.common.error_messages import get_error_message
from api.common.js_error import UNDEFINED
from api.common.shared_types import IngestResult
from api.documents.arrivals import ArrivalOriginalRef
from api.reconciliation import unattended_sweep
from api.sie.bank_file.arrival import record_bank_file_arrival
from api.sie.bank_file.currency_summary import dominant_currency
from api.sie.bank_file.parser import to_raw_transaction
from api.sie.bank_file.types import BankFileAccountIdentity, BankFileFormatId, BankFileParseIssue, ParsedBankTransaction
from api.transactions import announce_synced, ingest


@dataclass(frozen=True, slots=True)
class BankFileRefusal:
  code: str
  details: dict[str, Any] | None = None
  message_sv: str | None = None
  message_en: str | None = None


@dataclass(frozen=True, slots=True)
class ChosenLedger:
  """The ledger the import settles on; None: a file naming no known account, with no pick, imports unbound."""

  ledger: str | None


@dataclass(frozen=True, slots=True)
class BankFileArrival:
  """How the file came in. `keep_original` keeps it as it came, for a door that holds it now; without it the object
  stored at parse is read back."""

  fetched_by: dict[str, Any]
  via: Literal["app", "partner_api"]
  keep_original: Callable[[], Awaitable[ArrivalOriginalRef | None]] | None = None


@dataclass(frozen=True, slots=True)
class ImportBankFileInput:
  transactions: Sequence[ParsedBankTransaction]
  format: BankFileFormatId
  filename: str
  file_hash: str
  arrival: BankFileArrival
  # Decided by the door. None: the cash account `account` names, and unbound when it names none.
  settlement_account: str | None = None
  account: BankFileAccountIdentity | None = None
  raw_insert_only: bool = False  # A viewer's rows land raw: no matching, no categorizing, no sweep.
  unread_rows: Sequence[BankFileParseIssue] = field(default_factory=tuple)  # For a door whose caller saw no preview.


@dataclass(frozen=True, slots=True)
class BankFileImportResult:
  import_id: str
  ingest: IngestResult


async def choose_bank_file_ledger(
  ctx: OperationContext,
  transactions: Sequence[ParsedBankTransaction],
  account: BankFileAccountIdentity | None = None,
  settlement_account: Any = UNDEFINED,
) -> ChosenLedger | BankFileRefusal:
  """chooseBankFileLedger: the ledger a person's import settles on, checked before anything is written so a refusal
  leaves nothing behind: the one they picked (`settlement_account`, as the request carried it), or the one the file's
  own account already sits on.

  A row only binds to a cash_accounts row, so a picked bank ledger with none gets its manual cash account here; it was
  once silently dropped and the booking dialog fell back to 1930. A company card is imported to its own liability
  ledger, which must already exist: the import never creates a card."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log
  currency = dominant_currency(transactions)
  ledger = settlement_account

  if account is not None:
    try:
      match = await file_account.load_file_account_match(session, company_id, account, currency)
    except Exception as err:
      log.error("bank file account match failed", error=repr(err))  # noqa: TRY400 - logged as the TS log.error did
      return BankFileRefusal("BANK_FILE_EXECUTE_FAILED", {"reason": get_error_message(err)})
    if match and ledger is UNDEFINED:
      ledger = match["ledger_account"]
    elif match and isinstance(ledger, str) and ledger not in match["ledger_accounts"]:
      own = match["ledger_account"]
      return BankFileRefusal(
        "BANK_FILE_ACCOUNT_MISMATCH",
        {"account": own, "selected": ledger},
        message_sv=(
          f"Filen gäller bankkontot som finns på {own}, inte {ledger}. "
          + f"Importera den till {own}, så känns rader som redan hämtats från banken igen. "
          + "Ska bankkontot bokföras på ett annat konto? Byt under Inställningar > Kopplingar > Bank > Välj konton. Inget importerades."
        ),
        message_en=(
          f"This file is for the bank account set up on {own}, not {ledger}. "
          + f"Import it to {own} so rows already fetched from the bank are recognized. "
          + "To book the bank account on another ledger account, change it under Settings > Connections > Bank > Choose accounts. Nothing was imported."
        ),
      )

  if ledger is UNDEFINED:
    return ChosenLedger(None)

  if isinstance(ledger, str) and is_card_ledger_account(ledger):
    try:
      card = await load_card_ledgers.find_card_cash_account(session, company_id, ledger)
    except Exception as err:
      log.error("card settlement account lookup failed", error=repr(err), settlementAccount=ledger)  # noqa: TRY400 - as above
      return BankFileRefusal("BANK_FILE_EXECUTE_FAILED", {"reason": get_error_message(err)})
    # A card-shaped ledger that is no card of the company (2890 as a catch-all debt) takes no statement.
    if card is None:
      return BankFileRefusal("BANK_FILE_INVALID_SETTLEMENT_ACCOUNT", {"account": ledger})
    if not card["enabled"] or card["currency"].upper() != currency.upper():
      return BankFileRefusal("BANK_FILE_SETTLEMENT_ACCOUNT_UNAVAILABLE", {"account": ledger, "reason": "currency_mismatch" if card["enabled"] else "disabled"})
    return ChosenLedger(ledger)

  if not isinstance(ledger, str) or not is_cash_ledger(ledger):
    return BankFileRefusal("BANK_FILE_INVALID_SETTLEMENT_ACCOUNT")
  # An active class 19 account in this company's own chart: a cash account on a ledger the chart does not know would
  # strand every row at booking time.
  chart = await attempt(
    session,
    "SELECT account_number FROM chart_of_accounts WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND account_number = :a AND is_active",
    {"c": str(company_id), "a": ledger},
  )
  if chart.error is not None:
    log.error("settlement account chart lookup failed", error=db_message(chart.error), settlementAccount=ledger)
    return BankFileRefusal("BANK_FILE_EXECUTE_FAILED", {"reason": get_error_message(chart.error)})
  if chart.first is None:
    return BankFileRefusal("BANK_FILE_INVALID_SETTLEMENT_ACCOUNT", {"account": ledger})

  # One file is one physical account, denominated in the currency most of its rows use. Named after the ledger, not the
  # currency: two manual accounts in one currency must stay distinguishable in the account pickers.
  try:
    async with session.begin_nested():
      await cash_accounts.ensure_manual_cash_account(session, company_id, ledger, currency, f"Bankkonto {ledger}")
  except Exception as err:
    log.error("settlement cash account unavailable", error=repr(err), settlementAccount=ledger, currency=currency)  # noqa: TRY400 - as above
    return BankFileRefusal("BANK_FILE_SETTLEMENT_ACCOUNT_UNAVAILABLE", {"account": ledger, "reason": get_error_message(err)})
  return ChosenLedger(ledger)


async def import_bank_file(ctx: OperationContext, given: ImportBankFileInput) -> BankFileImportResult | BankFileRefusal:
  """importBankFile: record the import, ingest its rows, sweep an SIE overlap, announce the rows and record the arrival."""
  # A row sent without a date sorts last, as undefined does: the file then has no end date, and ingest refuses the row.
  dates = sorted((t.get("date") for t in given.transactions), key=lambda day: (day is None, day or ""))
  date_from = (dates[0] or None) if dates else None
  date_to = (dates[-1] or None) if dates else None
  try:
    return await _import(ctx, given, date_from, date_to)
  except Exception as err:
    ctx.log.exception("bank file execute failed")
    return BankFileRefusal("BANK_FILE_EXECUTE_FAILED", {"reason": get_error_message(err)})


async def _import(ctx: OperationContext, given: ImportBankFileInput, date_from: str | None, date_to: str | None) -> BankFileImportResult | BankFileRefusal:
  session, company_id, user_id, log = ctx.session, ctx.company_id, ctx.user_id, ctx.log
  settlement_account = given.settlement_account
  if settlement_account is None:
    match = await file_account.load_file_account_match(session, company_id, given.account, dominant_currency(given.transactions))
    settlement_account = match["ledger_account"] if match else None

  record = await attempt(
    session,
    """
      INSERT INTO bank_file_imports (user_id, company_id, filename, file_hash, file_format, transaction_count, status, date_from, date_to)
      VALUES (CAST(CAST(:user_id AS text) AS uuid), CAST(CAST(:company_id AS text) AS uuid), :filename, :file_hash, :file_format, :transaction_count,
              'processing', CAST(CAST(:date_from AS text) AS date), CAST(CAST(:date_to AS text) AS date))
      ON CONFLICT (company_id, file_hash) DO UPDATE SET
        user_id = EXCLUDED.user_id, filename = EXCLUDED.filename, file_format = EXCLUDED.file_format, transaction_count = EXCLUDED.transaction_count,
        status = EXCLUDED.status, date_from = EXCLUDED.date_from, date_to = EXCLUDED.date_to
      RETURNING id::text AS id
    """,
    {
      "user_id": str(user_id),
      "company_id": str(company_id),
      "filename": given.filename,
      "file_hash": given.file_hash,
      "file_format": given.format,
      "transaction_count": len(given.transactions),
      "date_from": date_from,
      "date_to": date_to,
    },
  )
  if record.error is not None or record.first is None:
    log.error("failed to create bank_file_imports record", error=db_message(record.error) if record.error else "no record returned")
    return BankFileRefusal("BANK_FILE_IMPORT_RECORD_FAILED", {"reason": get_error_message(record.error) if record.error else "unknown"})
  import_id: str = record.first["id"]

  sie_overlap = False
  if date_from:
    overlap = await attempt(
      session,
      f"""SELECT id FROM sie_imports WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND {SIE_IMPORT_IN_PLACE_SQL}
          AND fiscal_year_end >= CAST(CAST(:d AS text) AS date) LIMIT 1""",
      {"c": str(company_id), "d": date_from},
    )
    sie_overlap = overlap.first is not None

  # The stamp scopes the owner/admin undo's bulk delete to exactly this import's rows.
  options: dict[str, Any] = {"bankFileImportId": import_id}
  if settlement_account:
    options["settlementAccount"] = settlement_account
  if given.raw_insert_only:
    options["rawInsertOnly"] = True
  if sie_overlap:
    options["skipAutoCategorization"] = True
  rows = [to_raw_transaction(tx, given.format, index) for index, tx in enumerate(given.transactions)]
  async with session.begin_nested():
    result = await ingest.ingest_transactions(session, company_id, user_id, rows, options)

  first_error = result.get("first_error")
  if result["errors"] > 0 and first_error:
    log.error("bank file ingest reported insert errors", errorCount=result["errors"], **first_error)

  every_row_failed = result["errors"] > 0 and result["imported"] == 0
  updated = await attempt(
    session,
    """
      UPDATE bank_file_imports SET imported_count = :imported, duplicate_count = :duplicates, matched_count = :matched, status = :status, error_message = :error
      WHERE id = CAST(CAST(:i AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)
    """,
    {
      "imported": result["imported"],
      "duplicates": result["duplicates"],
      "matched": result["auto_matched_invoices"],
      "status": "failed" if every_row_failed else "completed",
      "error": _error_message(result, given.unread_rows),
      "i": import_id,
      "c": str(company_id),
    },
  )
  # The rows are in, so a failed status write fails nothing. It must not be silent either: an unchecked error here once
  # hid a phantom column, and the row stayed `processing` for ever.
  if updated.error is not None:
    log.warning("failed to finalize bank_file_imports record", importId=import_id, error=db_message(updated.error))

  # No sweep for a raw insert: it updates transactions, which a viewer cannot.
  if sie_overlap and result["imported"] > 0 and not given.raw_insert_only:
    await _sweep_overlap(ctx, import_id, date_from, date_to)

  if result["imported"] > 0 and result["transaction_ids"]:
    try:
      await announce_synced.announce_synced_transactions(
        session, company_id=company_id, user_id=user_id, transaction_ids=result["transaction_ids"], log=log, context={"importId": import_id}
      )
    except Exception as err:
      log.warning("transaction.synced event emission failed", error=repr(err))

  if not every_row_failed:
    await record_bank_file_arrival(
      session,
      company_id,
      import_id=import_id,
      file_hash=given.file_hash,
      filename=given.filename,
      file_format=given.format,
      transaction_count=len(given.transactions),
      imported_count=result["imported"],
      date_from=date_from,
      date_to=date_to,
      fetched_by=given.arrival.fetched_by,
      via=given.arrival.via,
      original=await given.arrival.keep_original() if given.arrival.keep_original else None,
    )
  return BankFileImportResult(import_id=import_id, ingest=result)


def _error_message(result: IngestResult, unread: Sequence[BankFileParseIssue]) -> str | None:
  """What the import's record says went wrong: the rows the database refused, then the rows the parser could not read."""
  problems: list[str] = []
  if result["errors"] > 0:
    first = result.get("first_error")
    if first:
      details = first.get("details")
      problems.append(f"{result['errors']} fel: {first['message']}{f' ({details})' if details else ''}")
    else:
      problems.append(f"{result['errors']} transactions failed to import")
  if unread:
    problems.append(f"{len(unread)} rader kunde inte läsas och importerades inte: rad {', '.join(str(issue['row']) for issue in unread)}")
  return ". ".join(problems) or None


async def _sweep_overlap(ctx: OperationContext, import_id: str, date_from: str | None, date_to: str | None) -> None:
  """The reconciliation sweep after a file that overlaps a SIE import: one scoped run per enabled cash account. At 0.9
  and above it links, the 0.75-0.89 band persists as suggestions. Non-critical: rows stay in "Att bokföra"."""
  log = ctx.log
  try:
    async with ctx.session.begin_nested():
      sweep = await unattended_sweep.run_unattended_reconciliation_sweep(ctx.session, ctx.company_id, ctx.user_id, date_from=date_from, date_to=date_to)
    summary = unattended_sweep.to_sweep_summary(sweep, date_from=date_from, date_to=date_to)
    stamped = await attempt(
      ctx.session,
      "UPDATE bank_file_imports SET sie_sweep = CAST(:s AS jsonb) WHERE id = CAST(CAST(:i AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)",
      {"s": json.dumps(summary), "i": import_id, "c": str(ctx.company_id)},
    )
    # The links and suggestions are written; only the summary is missing. Say so instead of letting the sweep look unrun.
    if stamped.error is not None:
      log.warning("failed to stamp sie_sweep summary on bank_file_imports", error=db_message(stamped.error))
    if sweep.applied > 0 or sweep.suggested > 0:
      log.info("post-import SIE reconciliation sweep", applied=sweep.applied, suggested=sweep.suggested, unmatched=sweep.unmatched)
  except Exception as err:
    log.warning("post-import SIE reconciliation sweep failed", error=repr(err))
