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
from typing import Any, Final
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts import service as currency
from api.bookkeeping import accruals_service
from api.bookkeeping.accruals_accounts import item_has_accrual, suggest_balance_account
from api.bookkeeping.accruals_service import AccrualScheduleSpec
from api.bookkeeping.invoice_line_vat_treatment import is_zero_rated_invoice_treatment, resolve_line_vat_treatment
from api.bookkeeping.service import get_revenue_account
from api.bookkeeping.supplier_invoice_description import supplier_invoice_reference
from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.dimensions import service as dimensions
from api.invoices import service as invoicing
from api.money import js_round2, to_double

log = structlog.get_logger("bookkeeping.accruals.from-invoices")


@dataclass
class ScheduleCreationResult:
  created: int = 0
  failed: int = 0
  # Months that were due at creation but could not be posted (they stay pending with last_error, retried by the cron
  # and Bokför förfallna). For an upplupen kostnad or intäkt every month is due at once, so a failure leaves the
  # interim account (29xx debited, 17xx credited) without its cost or revenue until the retry succeeds.
  releases_failed: int = 0


# The warning a door returns when a periodisering month could not be posted right after the registration
# (ScheduleCreationResult.releases_failed).
ACCRUAL_RELEASE_FAILED_WARNING: Final = {
  "code": "ACCRUAL_RELEASE_FAILED",
  "message_sv": (
    "Fakturan bokfördes, men en eller flera periodiseringsmånader kunde inte bokföras. "
    + "De står kvar som väntande med orsaken under Bokföring → Periodiseringar: åtgärda den och välj Bokför förfallna."
  ),
  "message_en": (
    "The invoice was booked, but one or more accrual months (periodiseringar) could not be posted. "
    + "They stay pending with the reason under Bokföring > Periodiseringar: fix it and choose Bokför förfallna."
  ),
}


@dataclass(frozen=True, slots=True)
class CustomerInvoiceAccrualPlan:
  """One periodiserad line of a customer invoice as its schedule takes it: the revenue account each month credits, the
  interim account (29xx förutbetald, 17xx upplupen) and the amount in kronor."""

  item: Mapping[str, Any]
  target_account: str
  balance_account: str
  total_sek: Any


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


async def _post_begun_months(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, schedule_id: str, result: ScheduleCreationResult, failure: str, invoice_id: Any
) -> None:
  """Post every month that has already begun (an upplupen kostnad or intäkt: all of them). A month that fails stays
  pending with last_error for the cron and Bokför förfallna; the count goes back so the door can say so now."""
  try:
    catch_up = await accruals_service.post_due_installments(session, company_id, user_id=user_id, schedule_id=schedule_id)
    result.releases_failed += catch_up.failed
  except PortStub:
    raise
  except Exception as error:
    result.releases_failed += 1
    log.error(failure, error=repr(error), companyId=str(company_id), entityId=str(invoice_id))


async def create_schedules_for_supplier_invoice(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  invoice: Mapping[str, Any],
  items: list[Mapping[str, Any]],
  origin_journal_entry_id: str,
) -> ScheduleCreationResult:
  """createSchedulesForSupplierInvoice: an expense schedule per accrual line not yet scheduled, on the line's interim
  account (or the suggested one), then its begun months posted, the failures counted in releases_failed."""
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
      reference = supplier_invoice_reference(invoice.get("supplier_invoice_number"), invoice.get("arrival_number"))
      schedule = await accruals_service.create_accrual_schedule(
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
          description=f"{invoicing.to_single_line(item.get('description'))} (leverantörsfaktura {reference})",
          dimensions=dimensions.merge_dimension_bags(default_dimensions, item.get("dimensions")),
        ),
        origin_journal_entry_id=origin_journal_entry_id,
        # The registration entry is dated invoice_date: a förutbetald kostnad (17xx) may never dissolve before it. An
        # upplupen kostnad (29xx) books on its own month-ends, before it.
        posting_floor_date=invoice["invoice_date"],
        # Catch-up runs below, so its failures reach the caller.
        post_catch_up=False,
      )
      result.created += 1
    except PortStub:
      raise
    except Exception as error:
      result.failed += 1
      log.error("failed to create accrual schedule for supplier invoice line", error=repr(error), companyId=str(company_id), entityId=str(invoice["id"]))
      continue
    await _post_begun_months(session, company_id, user_id, schedule["id"], result, "accrual catch-up posting failed for supplier invoice line", invoice["id"])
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
  """createSchedulesForCustomerInvoice: a revenue schedule per plan (customer_invoice_accrual_plans) not yet scheduled,
  then its begun months posted, the failures counted in releases_failed."""
  plans = customer_invoice_accrual_plans(invoice, items, entity_type)
  result = ScheduleCreationResult()
  if not plans:
    return result
  covered = await _covered_items(session, company_id, "invoice_item_id", "invoice_id", invoice["id"])

  # The revenue entry's interim 29xx/17xx line merges the same way (generatePerRateLines): item bag wins per key.
  default_dimensions = dimensions.coerce_dimensions_bag(invoice.get("default_dimensions"))
  invoice_number = invoice.get("invoice_number")

  for plan in plans:
    item = plan.item
    if item.get("id") and str(item["id"]) in covered:
      continue
    try:
      schedule = await accruals_service.create_accrual_schedule(
        session,
        company_id,
        user_id,
        AccrualScheduleSpec(
          direction="revenue",
          invoice_id=invoice["id"],
          invoice_item_id=item.get("id"),
          balance_account=plan.balance_account,
          target_account=plan.target_account,
          total_amount_sek=plan.total_sek,
          period_start=item["accrual_period_start"],
          period_end=item["accrual_period_end"],
          # Voucher text is one line by format (SIE #VER is one record per line).
          description=js_trim(f"{invoicing.to_single_line(item.get('description'))} (faktura {invoice_number if invoice_number is not None else ''})"),
          dimensions=dimensions.merge_dimension_bags(default_dimensions, item.get("dimensions")),
        ),
        origin_journal_entry_id=origin_journal_entry_id,
        # The revenue entry is dated invoice_date: a förutbetald intäkt (29xx) may never dissolve before it. An upplupen
        # intäkt (17xx) books on its own month-ends, before it.
        posting_floor_date=invoice["invoice_date"],
        # Catch-up runs below, so its failures reach the caller.
        post_catch_up=False,
      )
      result.created += 1
    except PortStub:
      raise
    except Exception as error:
      result.failed += 1
      log.error("failed to create accrual schedule for invoice line", error=repr(error), companyId=str(company_id), entityId=str(invoice["id"]))
      continue
    await _post_begun_months(session, company_id, user_id, schedule["id"], result, "accrual catch-up posting failed for invoice line", invoice["id"])
  return result


def customer_invoice_accrual_plans(invoice: Mapping[str, Any], items: list[Mapping[str, Any]], entity_type: str) -> list[CustomerInvoiceAccrualPlan]:
  """customerInvoiceAccrualPlans: the lines of a customer invoice that get a schedule, each with the accounts and the
  amount in kronor it is created with: a line with a periodisering period, not a text row, not a ROT/RUT deduction,
  and not a reverse-charge or export line, whose statutory account (3308/3305) keeps ruta 39/40 right and is never
  deferred (the generator applies the same exclusion, so the net stays there)."""
  plans: list[CustomerInvoiceAccrualPlan] = []
  for item in items:
    if not item_has_accrual(item) or item.get("line_type") == "text" or item.get("deduction_type"):
      continue
    target_account, special = _resolve_revenue_target(item, invoice.get("vat_treatment"), entity_type)
    if special:
      continue
    balance = item.get("accrual_balance_account")
    plans.append(
      CustomerInvoiceAccrualPlan(
        item=item,
        target_account=target_account,
        balance_account=balance if balance is not None else suggest_balance_account("revenue", target_account),
        total_sek=_total_sek(item, invoice),
      )
    )
  return plans


def _resolve_revenue_target(item: Mapping[str, Any], invoice_treatment: str | None, entity_type: str) -> tuple[str, bool]:
  """resolveRevenueTarget, as generatePerRateLines resolves it: the per-line override only for ordinary domestic
  rates; reverse charge (EU or domestic) and export force the statutory account and are flagged special (never
  deferrable)."""
  rate = item.get("vat_rate")
  treatment = resolve_line_vat_treatment(0 if rate is None else rate, invoice_treatment)
  special = is_zero_rated_invoice_treatment(treatment)
  account = item["revenue_account"] if not special and item.get("revenue_account") else get_revenue_account(treatment, entity_type)
  return account, special
