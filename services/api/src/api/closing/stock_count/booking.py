"""The lagerförändring on balansdagen (src/lib/bokslut/stock-count/booking.ts): the counted value per kind of stock against what the
ledger holds on its accounts at the end of the fiscal year, the difference booked on the stock account against its förändring account
(BAS 14xx against 49xx) as one bokslut verifikat through the posting port. The engine draws the number and the period lock and the
balance trigger apply: a closed or locked year refuses, with its own Swedish error. Only a signed count is booked, once per fiscal
year."""

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import document_service, posting_port
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.posting_types import BusinessEventDraft
from api.bookkeeping.year_end_business_events import posting_evidence
from api.closing.stock_count import repository
from api.closing.stock_count.errors import StockCountError
from api.closing.stock_count.register import build_stock_count_view, load_stock_count_record, load_stock_count_rows, write
from api.closing.stock_count.valuation import STOCK_CATEGORY_ACCOUNTS, stock_adjustment_lines, stock_adjustments
from api.money import sum_ore
from api.reports import service as reports

log = structlog.get_logger("bokslut/stock-count/booking")


async def fetch_stock_ledger_balances(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Decimal]:
  """The stock accounts' closing balances for the fiscal year (debit positive)."""
  accounts = {account for category in STOCK_CATEGORY_ACCOUNTS.values() for account in category.ledger}
  rows = (await reports.generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="include"))["rows"]
  return {row["account_number"]: row["closing_debit"] - row["closing_credit"] for row in rows if row["account_number"] in accounts}


async def preview_stock_count_booking(session: AsyncSession, company_id: UUID, count_id: str, *, record: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """StockCountBookingPreview: the counted and the ledger's totals, the adjustment per kind of stock and the verifikat's lines.
  `record` is the count when the caller already holds it."""
  if record is None:
    record = await load_stock_count_record(session, company_id, count_id)
  view = build_stock_count_view(record, await load_stock_count_rows(session, company_id, record["id"]))
  adjustments = stock_adjustments(view["totals"], await fetch_stock_ledger_balances(session, company_id, record["fiscal_period_id"]))
  return {
    "inventory_count_id": record["id"],
    "fiscal_period_id": record["fiscal_period_id"],
    "balance_date": record["balance_date"],
    "counted_total": view["total_value"],
    "ledger_total": sum_ore(adjustment["ledger"] for adjustment in adjustments),
    "adjustments": adjustments,
    "lines": stock_adjustment_lines(adjustments),
  }


def _business_event(record: Mapping[str, Any], amount: Decimal) -> BusinessEventDraft:
  evidence = posting_evidence(link_basis_columns("user_created"))
  return {
    "kind": "year_end.closing",
    "category": None,
    "occurredOn": record["balance_date"],
    "subject": {"type": "fiscal_period", "id": record["fiscal_period_id"]},
    "currency": "SEK",
    "amount": amount,
    "amountSek": amount,
    "evidence": evidence["evidence"],
    "pendingOperationId": evidence["pendingOperationId"],
    "mappingVersion": mapping_version("inventoryCount"),
    "jurisdiction": "SE",
  }


async def book_stock_count(session: AsyncSession, company_id: UUID, user_id: UUID, count_id: str) -> dict[str, Any]:
  """Book a signed count's lagerförändring and mark the count booked: `{count, entry, preview}`, the entry None when the ledger
  already holds the counted value."""
  record = await load_stock_count_record(session, company_id, count_id)
  statuses = await repository.lock_year(session, company_id, UUID(record["fiscal_period_id"]))
  status = statuses.pop(record["id"], None)
  if status == "booked":
    raise StockCountError("STOCK_COUNT_ALREADY_BOOKED")
  if status != "signed":
    raise StockCountError("STOCK_COUNT_NOT_SIGNED")
  if "booked" in statuses.values():
    raise StockCountError("STOCK_COUNT_ALREADY_BOOKED", {"fiscal_period_id": record["fiscal_period_id"]})

  preview = await preview_stock_count_booking(session, company_id, count_id, record=record)
  entry = None
  if preview["lines"]:
    amount = sum_ore(line["debit_amount"] for line in preview["lines"])
    entry = await posting_port.post_journal_entry(
      session,
      company_id,
      user_id,
      event=lambda: _business_event(record, amount),
      input_={
        "fiscal_period_id": record["fiscal_period_id"],
        "entry_date": record["balance_date"],
        "description": f"Lagerförändring enligt inventering per {record['balance_date']}",
        "source_type": "year_end",
        "lines": preview["lines"],
      },
    )

  values = {"status": "booked", "journal_entry_id": UUID(str(entry["id"])) if entry else None, "booked_at": datetime.now(UTC)}
  async with write(session):
    booked = await repository.update_count(session, company_id, UUID(record["id"]), status="signed", values=values)
  if booked is None:
    raise StockCountError("STOCK_COUNT_ALREADY_BOOKED")
  if entry and record["signed_document_id"]:
    await _link_signed_list(session, company_id, record, str(entry["id"]))
  return {"count": booked, "entry": entry, "preview": preview}


async def _link_signed_list(session: AsyncSession, company_id: UUID, record: Mapping[str, Any], entry_id: str) -> None:
  """The signed list is the verifikat's underlag (BFL 5 kap 6 §): linked, it is kept with the verifikat by the retention
  triggers."""
  try:
    async with session.begin_nested():
      await document_service.link_to_journal_entry(session, company_id, record["signed_document_id"], entry_id, link_basis_columns("system_derived"))
  except Exception as error:
    log.warning("signed inventory list not linked to the verifikat", countId=record["id"], entryId=entry_id, message=str(error))
