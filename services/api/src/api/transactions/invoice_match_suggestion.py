"""Invoice-match intercept of the categorize doors (port of src/lib/transactions/invoice-match-suggestion.ts, ported
early by banking.api.01).

A plain 244x categorization of a supplier payment, or 151x of an inbound payment, while an open invoice covers the
amount is refused with the candidates (TX_CATEGORIZE_SUGGEST_SI_MATCH / _CI_MATCH) so the user matches the invoice
instead; confirm_no_match keeps the plain categorization. Amounts are compared per currency band
(planAmountSweeps): an invoice in the transaction's own currency on its own amount, a kronor invoice on the stored
SEK values. The tolerance, sweeps and OCR keys are invoicing's (stubs until it lands).
"""

import re
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.logger import Logger
from api.invoices import service as invoices
from api.transactions.booking_duplicate import resolve_transaction_amount_sek

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))
_SUPPLIER_DEBIT = re.compile(r"^244\d$")
_CUSTOMER_CREDIT = re.compile(r"^151\d$")
_ANY_BALANCE = re.compile(r"^1\d{3}$")
_CASH = re.compile(r"^19\d{2}$")


def _currency_sql(currency: str) -> str:
  """currencyRowFilter: 'currency.is.null,currency.eq.SEK' for SEK, else `currency.eq.<code>`."""
  return "(currency IS NULL OR currency = 'SEK')" if currency == "SEK" else "currency = :sweep_currency"


async def _rows(session: AsyncSession, sql: Any, params: dict[str, Any]) -> list[dict[str, Any]]:
  """A failed read is no candidate (supabase-js answered `{ data: null }`)."""
  try:
    async with session.begin_nested():
      return [pg_row(r) for r in (await session.execute(sql, params)).mappings().all()]
  except DBAPIError:
    return []


def _window(tx_date: Any, days: int) -> tuple[str, str]:
  raw = tx_date.isoformat() if isinstance(tx_date, date) else str(tx_date)[:10]
  day = datetime.fromisoformat(raw).replace(tzinfo=UTC)
  return (day - timedelta(days=days)).date().isoformat(), (day + timedelta(days=days)).date().isoformat()


async def find_invoice_match_suggestion(session: AsyncSession, company_id: UUID | str, input_: Mapping[str, Any], log: Logger) -> dict[str, Any] | None:
  """`input_`: `{transaction, debitAccount, creditAccount, isBusiness, confirmNoMatch}`. `{code, details:
  {candidates}}` when an open invoice covers the payment, else None."""
  transaction = input_["transaction"]
  debit_account = input_["debitAccount"]
  credit_account = input_["creditAccount"]
  is_business = input_["isBusiness"]
  confirm_no_match = input_.get("confirmNoMatch")

  if confirm_no_match and _SUPPLIER_DEBIT.search(debit_account or ""):
    log.warning("supplier-invoice match suggestion bypassed", reason="confirm_no_match=true", debitAccount=debit_account, creditAccount=credit_account)
  if confirm_no_match and _CUSTOMER_CREDIT.search(credit_account or ""):
    log.warning("customer-invoice match suggestion bypassed", reason="confirm_no_match=true", debitAccount=debit_account, creditAccount=credit_account)

  amount = float(transaction["amount"])
  supplier_side = (
    not confirm_no_match and is_business and amount < 0 and _SUPPLIER_DEBIT.search(debit_account or "") and _ANY_BALANCE.search(credit_account or "")
  )
  customer_side = not confirm_no_match and is_business and amount > 0 and _CASH.search(debit_account or "") and _CUSTOMER_CREDIT.search(credit_account or "")
  if not supplier_side and not customer_side:
    return None

  pct = invoices.duplicate_amount_tolerance_pct()
  window_days = invoices.duplicate_date_window_days()
  reference = {
    "amount": amount,
    "currency": invoices.normalize_currency_code(transaction.get("currency")),
    "sek": resolve_transaction_amount_sek(transaction),
  }

  def row_amount(row: Mapping[str, Any]) -> dict[str, Any]:
    remaining = row.get("remaining_amount")
    remaining = remaining if remaining is not None else row.get("total")
    remaining = float(remaining if remaining is not None else 0)
    currency = invoices.normalize_currency_code(row.get("currency"))
    return {
      "amount": remaining,
      "currency": currency,
      "sek": invoices.invoice_amount_sek(remaining, currency, row.get("total"), row.get("total_sek"), row.get("exchange_rate")),
    }

  plan = invoices.plan_amount_sweeps(reference, pct)
  sweeps = plan["sweeps"]
  low_date, high_date = _window(transaction["date"], window_days)

  if supplier_side:
    if plan["crossCurrencyUnverifiable"]:
      log.warning(
        "supplier-invoice suggestion: cross-currency candidates not evaluated", reason="transaction_missing_sek_value", currency=reference["currency"]
      )
    supplier_ids: list[str] = []
    if transaction.get("merchant_name"):
      escaped = invoices.escape_like_pattern(transaction["merchant_name"])
      found = await _rows(session, text("SELECT id FROM suppliers WHERE company_id = :c AND name ILIKE :p LIMIT 10"), {"c": company_id, "p": f"%{escaped}%"})
      supplier_ids = [r["id"] for r in found]
    if supplier_ids:
      by_id: dict[str, dict[str, Any]] = {}
      for sweep in sweeps:
        rows = await _rows(
          session,
          text(f"""
            SELECT si.id, si.supplier_invoice_number, si.invoice_date, si.remaining_amount, si.total, si.currency, si.total_sek, si.exchange_rate,
                   (SELECT s.name FROM suppliers s WHERE s.id = si.supplier_id) AS supplier_name
              FROM supplier_invoices si
             WHERE si.company_id = :c AND si.supplier_id = ANY(:ids) AND si.status IN ('registered', 'approved', 'partially_paid', 'overdue')
               AND {_currency_sql(sweep["currency"]).replace("currency", "si.currency")}
               AND si.remaining_amount >= :lo AND si.remaining_amount <= :hi AND si.invoice_date >= CAST(:dlo AS date) AND si.invoice_date <= CAST(:dhi AS date)
             ORDER BY si.invoice_date DESC LIMIT 5
          """).bindparams(_IDS),
          {
            "c": company_id,
            "ids": supplier_ids,
            "sweep_currency": sweep["currency"],
            "lo": sweep["low"],
            "hi": sweep["high"],
            "dlo": low_date,
            "dhi": high_date,
          },
        )
        for row in rows:
          by_id.setdefault(row["id"], row)
      open_invoices = [inv for inv in by_id.values() if invoices.magnitudes_within_tolerance(reference, row_amount(inv), pct)]
      open_invoices.sort(key=lambda inv: inv["invoice_date"], reverse=True)
      open_invoices = open_invoices[:5]
      if open_invoices:
        return {
          "code": "TX_CATEGORIZE_SUGGEST_SI_MATCH",
          "details": {
            "candidates": [
              {
                "supplier_invoice_id": inv["id"],
                "invoice_number": inv["supplier_invoice_number"],
                "invoice_date": inv["invoice_date"],
                "remaining_amount": inv["remaining_amount"],
                "currency": inv["currency"],
                "supplier_name": inv["supplier_name"],
              }
              for inv in open_invoices
            ]
          },
        }

  if customer_side:
    if plan["crossCurrencyUnverifiable"]:
      log.warning(
        "customer-invoice suggestion: cross-currency candidates not evaluated", reason="transaction_missing_sek_value", currency=reference["currency"]
      )
    collected: list[str] = []
    for term in [t for t in (transaction.get("merchant_name"), transaction.get("description")) if t]:
      escaped = invoices.escape_like_pattern(term)
      for r in await _rows(session, text("SELECT id FROM customers WHERE company_id = :c AND name ILIKE :p LIMIT 10"), {"c": company_id, "p": f"%{escaped}%"}):
        if r["id"] not in collected:
          collected.append(r["id"])

    columns = """i.id, i.invoice_number, i.invoice_date, i.due_date, i.remaining_amount, i.total, i.currency, i.total_sek, i.exchange_rate,
                 (SELECT cu.name FROM customers cu WHERE cu.id = i.customer_id) AS customer_name"""

    def sweep_sql(sweep: Mapping[str, Any], by_customer: bool, limit: int) -> Any:
      customer = "AND i.customer_id = ANY(:ids)" if by_customer else ""
      sql = text(f"""
        SELECT {columns} FROM invoices i
         WHERE i.company_id = :c {customer} AND i.status IN ('sent', 'overdue', 'partially_paid')
           AND {_currency_sql(sweep["currency"]).replace("currency", "i.currency")}
           AND i.remaining_amount >= :lo AND i.remaining_amount <= :hi AND i.due_date >= CAST(:dlo AS date) AND i.due_date <= CAST(:dhi AS date)
         ORDER BY i.due_date DESC LIMIT {limit}
      """)
      return sql.bindparams(_IDS) if by_customer else sql

    def params(sweep: Mapping[str, Any]) -> dict[str, Any]:
      return {
        "c": company_id,
        "ids": collected,
        "sweep_currency": sweep["currency"],
        "lo": sweep["low"],
        "hi": sweep["high"],
        "dlo": low_date,
        "dhi": high_date,
      }

    candidates: list[dict[str, Any]] = []
    if collected:
      for sweep in sweeps:
        for row in await _rows(session, sweep_sql(sweep, True, 5), params(sweep)):
          if not invoices.magnitudes_within_tolerance(reference, row_amount(row), pct):
            continue
          if not any(c["id"] == row["id"] for c in candidates):
            candidates.append(row)

    normalized_ref = invoices.normalize_ocr_reference(transaction.get("reference"))
    if normalized_ref:
      for sweep in sweeps:
        for row in await _rows(session, sweep_sql(sweep, False, 20), params(sweep)):
          if not invoices.matches_normalized_reference(row["invoice_number"], normalized_ref):
            continue
          if not invoices.magnitudes_within_tolerance(reference, row_amount(row), pct):
            continue
          if not any(c["id"] == row["id"] for c in candidates):
            candidates.insert(0, row)

    if candidates:
      return {
        "code": "TX_CATEGORIZE_SUGGEST_CI_MATCH",
        "details": {
          "candidates": [
            {
              "invoice_id": inv["id"],
              "invoice_number": inv["invoice_number"],
              "invoice_date": inv["invoice_date"],
              "remaining_amount": inv["remaining_amount"] if inv["remaining_amount"] is not None else inv["total"],
              "currency": inv["currency"],
              "customer_name": inv["customer_name"],
              "match_reason": "ocr_exact" if invoices.matches_normalized_reference(inv["invoice_number"], normalized_ref) else "name_amount_fuzzy",
            }
            for inv in candidates[:5]
          ]
        },
      }
  return None
