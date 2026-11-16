"""src/lib/bookkeeping/currency-revaluation.ts against Node (fixtures from
docs/port/tools/parity/record_ledger_revaluation.py): fxExposureScope over every settings shape, and
previewCurrencyRevaluation over 400 seeded reskontras (revaluation_oracle.ts#previewFromTables).

The preview's IO is served from the case's tables the way the oracle's Supabase double served it: the open rows as
fetched, the settings row, the payment rows aggregated as fetchPaymentsAsOf does, and the closing rate from the
exchange_rates rows (None for a currency without one). What is compared is everything the preview computes from them:
the as-of outstanding, the partition into revalued and unconverted rows, the double arithmetic of every item, the
aggregated 1510/2440/3960/7960 lines and the totals. The reports reskontra helpers are owner fakes while they are
stubs (tests/ledger/owner_fakes.py).
"""

from collections.abc import Coroutine
from decimal import Decimal
from typing import Any

import pytest
from api.currency import revaluation, riksbanken
from api.currency.revaluation import fx_exposure_scope, preview_currency_revaluation
from api.money import from_double, round_ore_double
from api.reports import service as reports_service
from api.reports.service import PaymentsAsOf
from api.tests.ledger import owner_fakes


def test_fx_exposure_scope(parity_fixture, assert_parity) -> None:
  assert_parity(fx_exposure_scope, parity_fixture("ledger/fx_exposure_scope.expected.json.gz"))


def _run(coro: Coroutine[Any, Any, Any]) -> Any:
  """Drive a coroutine whose awaits never suspend (every collaborator here is an in-memory fake)."""
  try:
    coro.send(None)
  except StopIteration as done:
    return done.value
  coro.close()
  raise RuntimeError("the preview suspended on real IO")


def _payments_as_of(rows: list[dict[str, Any]], column: str, as_of_date: str) -> PaymentsAsOf:
  """fetchPaymentsAsOf's aggregation over the case's payment rows (already in id order)."""
  paid_through: dict[str, Decimal] = {}
  has_rows: set[str] = set()
  for row in rows:
    invoice_id = row.get(column)
    if not invoice_id:
      continue
    has_rows.add(invoice_id)
    if row["payment_date"] and row["payment_date"] <= as_of_date:
      prev = float(paid_through.get(invoice_id, 0))
      paid_through[invoice_id] = from_double(round_ore_double(prev + float(row["amount"] or 0)))
  return PaymentsAsOf(paid_through=paid_through, has_rows=has_rows)


def test_preview_currency_revaluation(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  owner_fakes.install(monkeypatch)
  tables: dict[str, list[dict[str, Any]]] = {}

  async def scope(session: Any, company_id: Any) -> str:
    rows = tables["company_settings"]
    return fx_exposure_scope(rows[0] if rows else None)

  async def receivables(session: Any, company_id: Any, as_of_date: str | None = None) -> list[dict[str, Any]]:
    return [dict(row) for row in tables["invoices"]]

  async def payables(session: Any, company_id: Any, as_of_date: str | None = None) -> list[dict[str, Any]]:
    return [dict(row) for row in tables["supplier_invoices"]]

  async def payments(session: Any, table: str, column: str, company_id: Any, as_of_date: str) -> PaymentsAsOf:
    return _payments_as_of(tables[table], column, as_of_date)

  async def closing_rate(currency: str, day: str | None = None, session: Any = None) -> Any:
    row = next((r for r in tables["exchange_rates"] if r["currency"] == currency and r["rate_date"] == day), None)
    return None if row is None else {"currency": currency, "rate": Decimal(row["rate"]), "date": row["observation_date"]}

  monkeypatch.setattr(revaluation, "fetch_fx_exposure_scope", scope)
  monkeypatch.setattr(revaluation, "get_open_foreign_currency_receivables", receivables)
  monkeypatch.setattr(revaluation, "get_open_foreign_currency_payables", payables)
  monkeypatch.setattr(reports_service, "fetch_payments_as_of", payments)
  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", closing_rate)

  def preview(case_tables: dict[str, list[dict[str, Any]]], company_id: str, closing_date: str) -> Any:
    tables.clear()
    tables.update(case_tables)
    return _run(preview_currency_revaluation(None, company_id, closing_date))  # type: ignore[arg-type]

  assert_parity(preview, parity_fixture("ledger/currency_revaluation_preview.expected.json.gz"))
