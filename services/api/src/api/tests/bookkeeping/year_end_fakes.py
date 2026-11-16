"""The other modules' functions the ported year-end service calls, faked while they are still PortStubs (reports'
trial balance, continuity check, opening balances and reskontra as-of helpers; ledger's currency revaluation and
dimension carry; import_export's registry-code check; closing's compute_object_closing_balances RPC; invoicing's
customer share; banking's unbooked counter). The pure ones carry their TS bodies; the readers are small SQL
equivalents of what the TS read. `install_year_end_fakes` swaps each in only while its owner's stub raises, so the
tests run the real code once the owners land.
"""

import inspect
from collections.abc import Callable
from datetime import date
from typing import Any

import pytest
from api.closing import service as closing
from api.currency import revaluation
from api.dimensions import service as dimensions
from api.invoices import service as invoicing
from api.money import js_math_round, round_ore_double
from api.reports import service as reports
from api.sie import service as sie
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.transactions import service as banking
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def _num(value: Any) -> float:
  return float(value) if value is not None else 0.0


async def generate_trial_balance(session: AsyncSession, company_id: Any, fiscal_period_id: str, *, closing_entry: str = "exclude") -> dict[str, Any]:
  """trial-balance.ts in brief: per account, the period's posted lines (its IB entry included; the closing entry only
  with closing_entry='include'), gross debit and credit, rounded like the TS."""
  rows = (
    (
      await session.execute(
        text("""
          SELECT l.account_number, COALESCE(MAX(c.account_name), l.account_number) AS account_name,
                 COALESCE(MAX(c.account_class), CAST(left(l.account_number, 1) AS integer)) AS account_class,
                 SUM(l.debit_amount) AS debit, SUM(l.credit_amount) AS credit
            FROM journal_entry_lines l
            JOIN journal_entries e ON e.id = l.journal_entry_id
            JOIN fiscal_periods p ON p.id = e.fiscal_period_id
            LEFT JOIN chart_of_accounts c ON c.company_id = e.company_id AND c.account_number = l.account_number
           WHERE e.company_id = :c AND e.fiscal_period_id = CAST(:p AS uuid) AND e.status IN ('posted', 'reversed')
             AND (:include OR p.closing_entry_id IS NULL OR e.id <> p.closing_entry_id)
           GROUP BY l.account_number
           ORDER BY l.account_number
        """),
        {"c": str(company_id), "p": str(fiscal_period_id), "include": closing_entry == "include"},
      )
    )
    .mappings()
    .all()
  )
  out = []
  for row in rows:
    debit, credit = js_math_round(_num(row["debit"]) * 100) / 100, js_math_round(_num(row["credit"]) * 100) / 100
    out.append(
      {
        "account_number": row["account_number"],
        "account_name": row["account_name"],
        "account_class": row["account_class"],
        "opening_debit": 0,
        "opening_credit": 0,
        "period_debit": debit,
        "period_credit": credit,
        "closing_debit": debit,
        "closing_credit": credit,
      }
    )
  total_debit = js_math_round(sum(r["closing_debit"] for r in out) * 100) / 100
  total_credit = js_math_round(sum(r["closing_credit"] for r in out) * 100) / 100
  return {"rows": out, "totalDebit": total_debit, "totalCredit": total_credit, "isBalanced": abs(total_debit - total_credit) < 0.01}


async def validate_balance_continuity(session: AsyncSession, company_id: Any, fiscal_period_id: str) -> dict[str, Any]:
  """continuity-check.ts in brief: the period's IB entry per balance-sheet account against the previous period's
  closing balance (closing entry included)."""
  period = (
    (await session.execute(text("SELECT * FROM fiscal_periods WHERE id = CAST(:p AS uuid)"), {"p": str(fiscal_period_id)})).mappings().one()
  )
  if period["previous_period_id"] is None or period["opening_balance_entry_id"] is None:
    return {"valid": True, "discrepancies": []}
  previous = await generate_trial_balance(session, company_id, str(period["previous_period_id"]), closing_entry="include")
  ub = {r["account_number"]: r["closing_debit"] - r["closing_credit"] for r in previous["rows"] if r["account_class"] in (1, 2)}
  ib_rows = (
    await session.execute(
      text("SELECT account_number, SUM(debit_amount - credit_amount) FROM journal_entry_lines WHERE journal_entry_id = :e GROUP BY account_number"),
      {"e": period["opening_balance_entry_id"]},
    )
  ).all()
  ib = {row[0]: _num(row[1]) for row in ib_rows}
  discrepancies = []
  for account in sorted(set(ub) | set(ib)):
    previous_ub, current_ib = round_ore_double(ub.get(account, 0)), round_ore_double(ib.get(account, 0))
    if previous_ub != current_ib:
      discrepancies.append(
        {"account_number": account, "previous_ub_net": previous_ub, "current_ib_net": current_ib, "difference": round_ore_double(current_ib - previous_ub)}
      )
  return {"valid": not discrepancies, "discrepancies": discrepancies}


async def get_opening_balances(session: AsyncSession, company_id: Any, period: dict[str, Any] | None, *, dimensions: Any = None) -> dict[str, Any]:
  """opening-balances.ts, the IB-entry path: per account, the opening_balance entry's debit and credit."""
  balances: dict[str, dict[str, float]] = {}
  if period is None or not period.get("opening_balance_entry_id"):
    return {"balances": balances, "obEntryId": None}
  rows = (
    await session.execute(
      text("SELECT account_number, SUM(debit_amount), SUM(credit_amount) FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid) GROUP BY 1"),
      {"e": str(period["opening_balance_entry_id"])},
    )
  ).all()
  for account, debit, credit in rows:
    balances[account] = {"debit": _num(debit), "credit": _num(credit)}
  return {"balances": balances, "obEntryId": str(period["opening_balance_entry_id"])}


async def preview_currency_revaluation(session: Any, company_id: Any, closing_date: str) -> dict[str, Any]:
  return {"items": [], "lines": [], "closingRates": {}, "totalGain": 0, "totalLoss": 0, "netEffect": 0}


async def execute_currency_revaluation(session: Any, company_id: Any, closing_date: str, fiscal_period_id: Any, user_id: Any = None) -> None:
  return None


async def fetch_payments_as_of(session: AsyncSession, table: str, invoice_id_column: str, company_id: Any, as_of_date: str) -> dict[str, Any]:
  """reskontra-payments.ts fetchPaymentsAsOf."""
  rows = (
    await session.execute(text(f"SELECT {invoice_id_column}, amount, payment_date FROM {table} WHERE company_id = :c ORDER BY id"), {"c": str(company_id)})
  ).all()
  paid_through: dict[str, float] = {}
  has_rows: set[str] = set()
  for invoice_id, amount, payment_date in rows:
    if invoice_id is None:
      continue
    key = str(invoice_id)
    has_rows.add(key)
    if payment_date is not None and payment_date.isoformat() <= as_of_date:
      paid_through[key] = round_ore_double(paid_through.get(key, 0) + _num(amount))
  return {"paidThrough": paid_through, "hasRows": has_rows}


async def fetch_credited_after(session: AsyncSession, table: str, company_id: Any, as_of_date: str) -> set[str]:
  """reskontra-payments.ts fetchCreditedAfter."""
  excluded = "('draft', 'cancelled')" if table == "invoices" else "('reversed')"
  rows = (
    await session.execute(
      text(f"""
        SELECT credited_invoice_id FROM {table}
         WHERE company_id = :c AND credited_invoice_id IS NOT NULL AND invoice_date > CAST(CAST(:d AS text) AS date) AND status NOT IN {excluded}
      """),
      {"c": str(company_id), "d": as_of_date},
    )
  ).all()
  return {str(row[0]) for row in rows}


def resolve_outstanding_as_of(invoice: dict[str, Any], total: float, live_outstanding: float, payments: dict[str, Any], as_of_date: str) -> dict[str, Any]:
  """reskontra-payments.ts resolveOutstandingAsOf."""
  if invoice["id"] in payments["hasRows"]:
    return {"outstanding": round_ore_double(total - payments["paidThrough"].get(invoice["id"], 0)), "basis": "payment_rows"}
  if invoice.get("paid_at"):
    return {"outstanding": live_outstanding if str(invoice["paid_at"])[:10] <= as_of_date else total, "basis": "paid_at"}
  if invoice["id"] in (payments.get("creditedAfter") or set()):
    return {"outstanding": total, "basis": "credit_note"}
  return {"outstanding": live_outstanding, "basis": "assumed"}


def outstanding_as_of(invoice: dict[str, Any], total: float, live_outstanding: float, payments: dict[str, Any], as_of_date: str) -> float:
  return resolve_outstanding_as_of(invoice, total, live_outstanding, payments, as_of_date)["outstanding"]


def today_iso_date() -> str:
  return date.today().isoformat()


def carries_object_balances(account_number: str) -> bool:
  return not account_number.startswith("26")


async def fetch_accumulating_dimensions(session: AsyncSession, company_id: Any) -> set[str]:
  rows = (await session.execute(text("SELECT sie_dim_no FROM dimensions WHERE company_id = :c AND resets_annually = false"), {"c": str(company_id)})).all()
  return {str(int(row[0])) for row in rows}


def split_balance_lines(target_account: str, total: Any, parts: list[dict[str, Any]] | None, line_description: str) -> list[dict[str, Any]]:
  """dimension-carry.ts splitBalanceLines."""
  lines: list[dict[str, Any]] = []

  def push(amount: float, bag: dict[str, str] | None = None) -> None:
    rounded = round_ore_double(amount)
    if rounded == 0:
      return
    line = {
      "account_number": target_account,
      "debit_amount": rounded if rounded > 0 else 0,
      "credit_amount": abs(rounded) if rounded < 0 else 0,
      "line_description": line_description,
    }
    if bag is not None:
      line["dimensions"] = bag
    lines.append(line)

  tagged = 0.0
  for part in parts or []:
    push(part["amount"], part["dimensions"])
    tagged = round_ore_double(tagged + round_ore_double(part["amount"]))
  push(round_ore_double(float(total) - tagged))
  return lines


def is_valid_registry_code(code: str) -> bool:
  return 1 <= len(code) <= 40 and not any(ch in code for ch in '"{}')


async def compute_object_closing_balances(session: Any, company_id: Any, fiscal_period_id: Any, dim_nos: list[str]) -> list[dict[str, Any]]:
  return []


def invoice_customer_share(invoice: dict[str, Any]) -> float:
  """customer-share.ts invoiceCustomerShare."""
  deduction = abs(invoice.get("deduction_total") or 0)
  if not (deduction > 0):
    return invoice["total"]
  reclaimed_raw = abs(invoice.get("deduction_reclaimed_total") or 0)
  reclaimed = min(reclaimed_raw, deduction) if reclaimed_raw > 0 else 0
  sign = 1 if invoice["total"] > 0 else -1 if invoice["total"] < 0 else 0
  return round_ore_double(invoice["total"] - sign * (deduction - reclaimed))


def invoice_customer_outstanding(invoice: dict[str, Any], paid: float) -> float:
  return round_ore_double(invoice_customer_share(invoice) - paid)


async def count_unbooked_bank_transactions(session: Any, company_id: Any, *, from_date: str | None = None, to_date: str | None = None) -> dict[str, int]:
  return {"total": 0, "untriaged": 0, "business_unbooked": 0}


def _is_stub(fn: Callable[..., Any]) -> bool:
  return "raise PortStub(" in inspect.getsource(fn)


_FAKES: tuple[tuple[Any, str, Callable[..., Any]], ...] = (
  (reports, "generate_trial_balance", generate_trial_balance),
  (reports, "validate_balance_continuity", validate_balance_continuity),
  (reports, "get_opening_balances", get_opening_balances),
  (reports, "fetch_payments_as_of", fetch_payments_as_of),
  (reports, "fetch_credited_after", fetch_credited_after),
  (reports, "resolve_outstanding_as_of", resolve_outstanding_as_of),
  (reports, "outstanding_as_of", outstanding_as_of),
  (reports, "today_iso_date", today_iso_date),
  (revaluation, "preview_currency_revaluation", preview_currency_revaluation),
  (revaluation, "execute_currency_revaluation", execute_currency_revaluation),
  (dimensions, "carries_object_balances", carries_object_balances),
  (dimensions, "fetch_accumulating_dimensions", fetch_accumulating_dimensions),
  (dimensions, "split_balance_lines", split_balance_lines),
  (sie, "is_valid_registry_code", is_valid_registry_code),
  (closing, "compute_object_closing_balances", compute_object_closing_balances),
  (invoicing, "invoice_customer_share", invoice_customer_share),
  (banking, "count_unbooked_bank_transactions", count_unbooked_bank_transactions),
)


def install_year_end_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
  """The engine's owner fakes plus the year-end service's, each only while its owner's stub raises."""
  fake_engine_owner_stubs(monkeypatch)
  # The engine fake's customer outstanding is Decimal-based; the cut-off reads it as the TS's double.
  if _is_stub(invoicing.invoice_customer_outstanding) or invoicing.invoice_customer_outstanding.__module__.startswith("api.tests"):
    monkeypatch.setattr(invoicing, "invoice_customer_outstanding", invoice_customer_outstanding)
  for module, name, fake in _FAKES:
    if _is_stub(getattr(module, name)):
      monkeypatch.setattr(module, name, fake)
