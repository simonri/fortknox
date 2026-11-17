"""Bridges invoice flows to accrual schedules (lib/bookkeeping/accruals/from-invoices.ts; bookkeeping.api.02): after
the registration/revenue entry is committed, every line that carries a periodisering period gets a schedule (plus the
synchronous catch-up posting for months that already began).

Idempotent per line: lines already covered by a schedule are skipped, so a retried call never double-schedules.
Failures are logged and counted, never raised: the origin entry is already committed and must not be rolled back by
a schedule hiccup; the caller surfaces a warning instead.
"""

# ruff: noqa: TRY400 - log.error is the TS log.error, logged without a traceback

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts import service as currency
from api.bookkeeping import accruals_service
from api.bookkeeping.accruals_accounts import item_has_accrual, suggest_balance_account
from api.bookkeeping.accruals_service import AccrualScheduleSpec
from api.bookkeeping.service import get_revenue_account
from api.common.port_stub import PortStub
from api.dimensions import service as dimensions
from api.invoices import service as invoicing
from api.money import js_round2, to_double

log = structlog.get_logger("bookkeeping.accruals.from-invoices")


@dataclass
class ScheduleCreationResult:
  created: int = 0
  failed: int = 0


async def _covered_items(session: AsyncSession, company_id: UUID | str, column: str, origin_column: str, origin_id: Any) -> set[Any]:
  """The item ids already scheduled for the invoice (the TS left the read's error unread: nothing is covered)."""
  try:
    async with session.begin_nested():
      rows = await session.execute(
        text(f"SELECT {column}::text FROM accrual_schedules WHERE company_id = :c AND {origin_column}::text = :origin"),
        {"c": str(company_id), "origin": str(origin_id)},
      )
      return set(rows.scalars())
  except DBAPIError:
    return set()


def _total_sek(item: Mapping[str, Any], invoice: Mapping[str, Any]) -> Any:
  """`Math.round(resolveSekAmount(item.line_total, null, invoice.currency, invoice.exchange_rate) * 100) / 100`."""
  return js_round2(to_double(currency.resolve_sek_amount(item["line_total"], None, invoice.get("currency"), invoice.get("exchange_rate"))))


async def create_schedules_for_supplier_invoice(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  invoice: Mapping[str, Any],
  items: list[Mapping[str, Any]],
  origin_journal_entry_id: str,
) -> ScheduleCreationResult:
  """createSchedulesForSupplierInvoice: an expense schedule per accrual line not yet scheduled, on the line's 17xx
  interim account (or the suggested one), dated no earlier than the invoice_date the registration entry carries."""
  accrual_items = [item for item in items if item_has_accrual(item)]
  result = ScheduleCreationResult()
  if not accrual_items:
    return result
  covered = await _covered_items(session, company_id, "supplier_invoice_item_id", "supplier_invoice_id", invoice["id"])

  # The registration entry's interim 17xx line merges the same way (groupExpenseBuckets): the schedule's bag must
  # match the origin so the dissolutions keep the per-dimension interim balance at zero.
  default_dimensions = dimensions.coerce_dimensions_bag(invoice.get("default_dimensions"))

  for item in accrual_items:
    if item.get("id") and str(item["id"]) in covered:
      continue
    try:
      balance = item.get("accrual_balance_account")
      await accruals_service.create_accrual_schedule(
        session,
        company_id,
        user_id,
        AccrualScheduleSpec(
          direction="expense",
          supplier_invoice_id=invoice["id"],
          supplier_invoice_item_id=item.get("id"),
          balance_account=balance if balance is not None else suggest_balance_account("expense", item["account_number"]),
          target_account=item["account_number"],
          total_amount_sek=_total_sek(item, invoice),
          period_start=item["accrual_period_start"],
          period_end=item["accrual_period_end"],
          description=f"{invoicing.to_single_line(item.get('description'))} (leverantörsfaktura {invoice.get('supplier_invoice_number')})",
          dimensions=dimensions.merge_dimension_bags(default_dimensions, item.get("dimensions")),
        ),
        origin_journal_entry_id=origin_journal_entry_id,
        # The registration entry is dated invoice_date: dissolutions may never precede it.
        posting_floor_date=invoice["invoice_date"],
      )
      result.created += 1
    except PortStub:
      raise
    except Exception as error:
      result.failed += 1
      log.error("failed to create accrual schedule for supplier invoice line", error=repr(error), companyId=str(company_id), entityId=str(invoice["id"]))
  return result


async def create_schedules_for_customer_invoice(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  invoice: Mapping[str, Any],
  items: list[Mapping[str, Any]],
  origin_journal_entry_id: str,
  entity_type: str = "enskild_firma",
) -> ScheduleCreationResult:
  """createSchedulesForCustomerInvoice: a revenue schedule per accrual line (not text, not a ROT/RUT deduction) not
  yet scheduled, on its 29xx interim account; reverse charge and export lines keep their statutory account and are
  never deferred."""
  accrual_items = [item for item in items if item_has_accrual(item) and item.get("line_type") != "text" and not item.get("deduction_type")]
  result = ScheduleCreationResult()
  if not accrual_items:
    return result
  covered = await _covered_items(session, company_id, "invoice_item_id", "invoice_id", invoice["id"])

  # The revenue entry's interim 29xx line merges the same way (generatePerRateLines): item bag wins per key.
  default_dimensions = dimensions.coerce_dimensions_bag(invoice.get("default_dimensions"))

  for item in accrual_items:
    if item.get("id") and str(item["id"]) in covered:
      continue
    target_account, special = _resolve_revenue_target(item, invoice.get("vat_treatment"), entity_type)
    # reverse_charge/export keep 3308/3305 so ruta 39/40 stay right: the generator never defers them either.
    if special:
      continue
    try:
      balance = item.get("accrual_balance_account")
      invoice_number = invoice.get("invoice_number")
      await accruals_service.create_accrual_schedule(
        session,
        company_id,
        user_id,
        AccrualScheduleSpec(
          direction="revenue",
          invoice_id=invoice["id"],
          invoice_item_id=item.get("id"),
          balance_account=balance if balance is not None else suggest_balance_account("revenue", target_account),
          target_account=target_account,
          total_amount_sek=_total_sek(item, invoice),
          period_start=item["accrual_period_start"],
          period_end=item["accrual_period_end"],
          # Voucher text is one line by format (SIE #VER is one record per line).
          description=_js_trim(f"{invoicing.to_single_line(item.get('description'))} (faktura {invoice_number if invoice_number is not None else ''})"),
          dimensions=dimensions.merge_dimension_bags(default_dimensions, item.get("dimensions")),
        ),
        origin_journal_entry_id=origin_journal_entry_id,
        posting_floor_date=invoice["invoice_date"],
      )
      result.created += 1
    except PortStub:
      raise
    except Exception as error:
      result.failed += 1
      log.error("failed to create accrual schedule for invoice line", error=repr(error), companyId=str(company_id), entityId=str(invoice["id"]))
  return result


def _js_trim(value: str) -> str:
  return value.strip(" \t\n\v\f\r                 　﻿")


def _resolve_revenue_target(item: Mapping[str, Any], invoice_treatment: str | None, entity_type: str) -> tuple[str, bool]:
  """resolveRevenueTarget, as generatePerRateLines resolves it: the per-line override only for ordinary domestic
  rates; reverse_charge/export force the statutory account and are flagged special (never deferrable)."""
  rate = item.get("vat_rate")
  rate = 0 if rate is None else rate
  treatment = invoice_treatment if rate == 0 and invoice_treatment in ("reverse_charge", "export") else invoicing.get_vat_treatment_for_rate(rate)
  special = treatment in ("reverse_charge", "export")
  account = item["revenue_account"] if not special and item.get("revenue_account") else get_revenue_account(treatment, entity_type)
  return account, special
