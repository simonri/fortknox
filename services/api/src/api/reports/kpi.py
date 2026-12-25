"""Nyckeltal: the figures and the reads behind them (port of src/lib/reports/kpi.ts and of the get_paid_invoice_days and
get_kpi_supplier_invoices RPCs, db_objects: python_service)."""

from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.db_error import db_error
from api.currency.currency_utils import resolve_sek_amount
from api.money import from_double, js_math_round, js_round2, to_double
from api.reports.vat_accounts import VAT_INPUT_ACCOUNTS, VAT_OUTPUT_ACCOUNTS

_ZERO = Decimal(0)
TOP_SUPPLIERS_LIMIT = 7
"""Default size of the "Största leverantörer" list."""


def _percent_of(part: Decimal, whole: Decimal) -> Decimal:
  """`Math.round((part / whole) * 10000) / 100`."""
  return from_double(js_math_round(to_double(part) / to_double(whole) * 10_000) / 100)


def calculate_gross_margin(income_statement: Mapping[str, Any]) -> Decimal | None:
  """calculateGrossMargin: (revenue - cost of goods, class 4) / revenue in percent; None without revenue."""
  revenue = income_statement["total_revenue"]
  if revenue == 0:
    return None
  cogs = sum(
    (s["subtotal"] for s in income_statement["expense_sections"] if any(r["account_number"].startswith("4") for r in s["rows"])),
    _ZERO,
  )
  return _percent_of(revenue - cogs, revenue)


def calculate_expense_ratio(income_statement: Mapping[str, Any]) -> Decimal | None:
  """calculateExpenseRatio: total expenses / total revenue in percent; None without revenue."""
  revenue = income_statement["total_revenue"]
  return None if revenue == 0 else _percent_of(income_statement["total_expenses"], revenue)


def cash_position_rows[Row: Mapping[str, Any]](rows: Iterable[Row], accounts: Collection[str] | None = None) -> list[Row]:
  """cashPositionRows: the trial balance rows the cash position sums: the `accounts` override when set, else every 19xx."""
  return [r for r in rows if (r["account_number"] in accounts if accounts else r["account_number"].startswith("19"))]


def calculate_cash_position(rows: Iterable[Mapping[str, Any]], accounts: Collection[str] | None = None) -> Decimal:
  """calculateCashPosition: the closing balance of those rows."""
  return js_round2(sum((r["closing_debit"] - r["closing_credit"] for r in cash_position_rows(rows, accounts)), _ZERO))


def calculate_vat_liability(rows: Iterable[Mapping[str, Any]], accounts: Collection[str] | None = None) -> Decimal:
  """calculateVatLiability: the moms on 26xx no momsredovisning has moved yet (positive = att betala): the declaration's output
  VAT accounts minus its input VAT accounts.

  Not ruta 49: 2650 and 1650 are left out, so an amount a momsredovisning cleared to them drops out. Reverse-charge and import
  pairs (2614 credit, 2645 debit) net to zero (#715). `accounts` overrides the list; 264x counts as input, other 26xx as output."""
  wanted = accounts or (*VAT_OUTPUT_ACCOUNTS, *VAT_INPUT_ACCOUNTS)
  # Output minus input is credit minus debit for both sides.
  net = (r["closing_credit"] - r["closing_debit"] for r in rows if r["account_number"] in wanted and r["account_number"].startswith("26"))
  return js_round2(sum(net, _ZERO))


# The RPCs were SECURITY INVOKER: a signed-in non-member read nothing.
_MEMBER = "(app.current_user_id() IS NULL OR public.caller_is_company_member(CAST(:c AS uuid)))"
# In id order: aggregate_top_suppliers' first-seen order for ties depends on it.
_SUPPLIER_INVOICES = text(f"""
  SELECT si.supplier_id::text AS supplier_id, s.name AS supplier_name, si.total, si.total_sek, si.currency, si.exchange_rate
  FROM public.supplier_invoices si
  LEFT JOIN public.suppliers s ON s.id = si.supplier_id
  WHERE si.company_id = CAST(:c AS uuid) AND {_MEMBER} AND si.invoice_date BETWEEN :from AND :to AND si.status <> 'credited'
  ORDER BY si.id
""")
# Whole days from the invoice date to paid_at in milliseconds, as a JS Date holds it, floored and never negative.
_PAID_INVOICE_DAYS = text(f"""
  SELECT count(*) AS invoice_count,
         coalesce(sum(greatest(0, floor(
           (floor(extract(epoch FROM i.paid_at) * 1000) - (i.invoice_date - DATE '1970-01-01')::numeric * 86400000) / 86400000
         ))), 0) AS total_days
  FROM public.invoices i
  WHERE i.company_id = CAST(:c AS uuid)
    AND {_MEMBER}
    AND i.status = 'paid'
    AND i.paid_at >= CAST(:from AS date)::timestamptz
    AND i.paid_at < CAST(:paid_before AS date)::timestamptz
""")


async def fetch_top_supplier_invoices(session: AsyncSession, company_id: UUID | str, period_start: str, period_end: str) -> dict[str, Any]:
  """fetchTopSupplierInvoices: {data, error}: the period's supplier invoices behind "Största leverantörer", credited ones left out.
  A failed read is a value ({message}), not raised: the report renders the rest and logs it."""
  params = {"c": str(company_id), "from": date.fromisoformat(period_start), "to": date.fromisoformat(period_end)}
  try:
    async with session.begin_nested():
      rows = [dict(row) for row in (await session.execute(_SUPPLIER_INVOICES, params)).mappings()]
  except DBAPIError as error:
    return {"data": None, "error": {"message": str(db_error(error, None)) or "Unknown error"}}
  for row in rows:
    name = row.pop("supplier_name")
    row["supplier"] = {"id": row["supplier_id"], "name": name} if row["supplier_id"] and name is not None else None
  return {"data": rows, "error": None}


def aggregate_top_suppliers(rows: Sequence[Mapping[str, Any]], limit: int = TOP_SUPPLIERS_LIMIT) -> dict[str, Any]:
  """aggregateTopSuppliers: {suppliers: [{supplier_id, supplier_name, total}], unconvertedFxCount}: spend per supplier in SEK,
  largest first. A foreign invoice with neither a stored SEK total nor a rate is counted, never added at its raw amount."""
  totals: dict[str, dict[str, Any]] = {}
  unconverted_fx_count = 0
  for row in rows:
    if not row["supplier_id"] or not (row["supplier"] or {}).get("name"):
      continue
    rate = row["exchange_rate"]
    if row["currency"] and row["currency"] != "SEK" and row["total_sek"] is None and not (rate is not None and rate > 0):
      unconverted_fx_count += 1
      continue
    amount = Decimal(str(resolve_sek_amount(row["total"] or _ZERO, row["total_sek"], row["currency"], rate)))
    supplier = totals.setdefault(row["supplier_id"], {"supplier_id": row["supplier_id"], "supplier_name": row["supplier"]["name"], "total": _ZERO})
    supplier["total"] += amount
  suppliers = sorted(({**s, "total": js_round2(s["total"])} for s in totals.values()), key=lambda s: -s["total"])
  return {"suppliers": suppliers[:limit], "unconvertedFxCount": unconverted_fx_count}


async def fetch_payment_days_in_range(session: AsyncSession, company_id: UUID | str, from_date: str, to_date: str) -> dict[str, Any]:
  """fetchPaymentDaysInRange: {invoiceCount, totalDays} of the customer invoices whose payment landed inside the range, so the
  figure describes the reported period. Raises on a failed read."""
  params = {"c": str(company_id), "from": date.fromisoformat(from_date), "paid_before": date.fromisoformat(add_days_iso(to_date, 1))}
  try:
    row = (await session.execute(_PAID_INVOICE_DAYS, params)).one()
  except DBAPIError as error:
    raise db_error(error, "get_paid_invoice_days failed") from error
  return {"invoiceCount": row.invoice_count, "totalDays": int(row.total_days)}


def average_payment_days(totals: Mapping[str, Any]) -> int | None:
  """averagePaymentDays: rounded; None below five paid invoices, too few to say anything."""
  if totals["invoiceCount"] < 5:
    return None
  return int(js_math_round(totals["totalDays"] / totals["invoiceCount"]))


async def fetch_kpi_account_overrides(session: AsyncSession, company_id: UUID | str) -> dict[str, list[str]]:
  """fetchKpiAccountOverrides: the company's own accounts for cashPosition and vatLiability, empty when none are stored."""
  row = await session.execute(
    text("SELECT value FROM extension_data WHERE company_id = CAST(:c AS uuid) AND extension_id = 'core/kpi' AND key = 'preferences'"),
    {"c": str(company_id)},
  )
  value = row.scalar_one_or_none()
  return (value.get("accountOverrides") if isinstance(value, dict) else None) or {}


def kpi_receivables_as_of(range_end: str, today: str | None = None) -> str | None:
  """kpiReceivablesAsOf: the date the receivables are measured at: the range end when it is past, else None (the live state)."""
  return range_end if range_end < (today or today_iso_stockholm()) else None
