"""Shared fixtures for the customer-invoice verifikat tests (bookkeeping.api.06).

Accounted's tests mocked the engine's findFiscalPeriod ('period-1') and createJournalEntry (echoing the input back as
the entry) and read the input it was called with; `captured` replaces the same two engine functions and records the
inputs. Owner stubs the line builders call are faked with their TS bodies only while they are still PortStubs
(`fake_while_stubbed`): ledger's currency-utils (resolveSekAmountOrNull / resolveSekAmount / buildCurrencyMetadata)
and dimension resolver, invoicing's getVatTreatmentForRate, computeDeduction (with computeLineNet and the deduction
rates of rot-rut-rules.ts) and getDisplayTotal.
"""

import math
from decimal import Decimal
from typing import Any

import pytest
from api.accounts import service as currency
from api.bookkeeping import engine
from api.dimensions import service as dimensions
from api.invoices import service as invoicing
from api.money import js_math_round, round_ore_double, to_double
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs
from api.tests.bookkeeping.counterparty_fakes import build_currency_metadata, merge_dimension_bags
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.tenancy.conftest import fake_while_stubbed


def resolve_sek_amount_or_null(amount: Any, amount_sek: Any, currency_code: str | None, exchange_rate: Any) -> Any:
  """currency-utils.ts resolveSekAmountOrNull, in doubles."""
  if not currency_code or currency_code == "SEK":
    return amount
  if amount_sek is not None:
    return js_math_round(to_double(amount_sek) * 100) / 100
  if exchange_rate is not None and to_double(exchange_rate) > 0:
    return js_math_round(to_double(amount) * to_double(exchange_rate) * 100) / 100
  return None


def get_vat_treatment_for_rate(rate: Any) -> str:
  """vat-rules.ts getVatTreatmentForRate (a switch on the number)."""
  return {25: "standard_25", 12: "reduced_12", 6: "reduced_6", 0: "exempt"}.get(to_double(rate), "standard_25")  # type: ignore[call-overload]


_GRON_TEKNIK_PERCENT = {"INSTALLATION_SOLCELLER": 0.15, "INSTALLATION_LAGRING": 0.50, "INSTALLATION_LADDPUNKT": 0.50}


def _deduction_percent(kind: str | None, work_type: str | None) -> float | None:
  if not kind:
    return None
  if kind == "rot":
    return 0.30
  if kind == "rut":
    return 0.50
  if kind == "gron_teknik":
    trimmed = work_type.strip() if isinstance(work_type, str) else ""
    return _GRON_TEKNIK_PERCENT.get(trimmed) if trimmed else None
  return None


def _compute_line_net(quantity: Any, unit_price: Any, discount_percent: Any) -> float:
  """line-amounts.ts computeLineNet."""
  raw = (to_double(quantity or 0) or 0.0) * (to_double(unit_price or 0) or 0.0)
  if discount_percent is None or not to_double(discount_percent) > 0:
    return raw
  gross = round_ore_double(raw)
  discount = round_ore_double(gross * to_double(discount_percent) / 100)
  return round_ore_double(gross - discount)


def compute_deduction(item: Any) -> float:
  """rot-rut-rules.ts computeDeduction."""
  if not item.get("deduction_type"):
    return 0.0
  percent = _deduction_percent(item["deduction_type"], item.get("work_type"))
  if percent is None:
    return 0.0
  line_total = _compute_line_net(item.get("quantity"), item.get("unit_price"), item.get("discount_percent"))
  if line_total <= 0:
    return 0.0
  rate = to_double(item["vat_rate"]) if item.get("vat_rate") is not None else 0.0
  line_vat = js_math_round(line_total * rate / 100 * 100) / 100 if rate > 0 else 0.0
  incl = line_total + line_vat
  capped = min(incl * percent, incl)
  return js_math_round(capped * 100) / 100


def get_display_total(invoice: Any, company: Any) -> dict[str, Any]:
  """rounding.ts getDisplayTotal: SEK only, `invoice.ore_rounding ?? company?.ore_rounding ?? true`, half a krona
  rounds away from zero."""
  enabled = invoice.get("ore_rounding")
  if enabled is None and company is not None:
    enabled = company.get("ore_rounding")
  if enabled is None:
    enabled = True
  total = to_double(invoice["total"])
  if not enabled or invoice.get("currency") != "SEK":
    return {"displayed": total, "rounding_delta": 0.0, "applies": False}
  rounded = math.copysign(1.0, total) * js_math_round(abs(total)) if total != 0 else total
  if rounded == total:
    return {"displayed": total, "rounding_delta": 0.0, "applies": False}
  return {"displayed": rounded, "rounding_delta": js_math_round((rounded - total) * 100) / 100, "applies": True}


def fake_invoice_owner_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)
  fake_currency_owner_stubs(monkeypatch)
  fake_while_stubbed(monkeypatch, currency, "resolve_sek_amount_or_null", resolve_sek_amount_or_null, 1, None, "SEK", None)
  fake_while_stubbed(monkeypatch, currency, "build_currency_metadata", build_currency_metadata, "SEK", None, None)
  fake_while_stubbed(monkeypatch, dimensions, "merge_dimension_bags", merge_dimension_bags, None, None)
  fake_while_stubbed(monkeypatch, invoicing, "get_vat_treatment_for_rate", get_vat_treatment_for_rate, 25)
  fake_while_stubbed(monkeypatch, invoicing, "compute_deduction", compute_deduction, {})
  fake_while_stubbed(monkeypatch, invoicing, "get_display_total", get_display_total, {"total": 1, "currency": "SEK"}, None)


class Captured:
  """The inputs the mocked createJournalEntry was called with, in call order."""

  def __init__(self) -> None:
    self.inputs: list[dict[str, Any]] = []
    self.period: str | None = "period-1"
    self.period_lookups: list[tuple[Any, str]] = []
    """(company_id, date) of every findFiscalPeriod call."""

  @property
  def input(self) -> dict[str, Any]:
    return self.inputs[0]


def make_captured(monkeypatch: pytest.MonkeyPatch) -> Captured:
  """The `captured` fixture (tests/bookkeeping/conftest.py)."""
  fake_invoice_owner_stubs(monkeypatch)
  state = Captured()

  async def find_fiscal_period(_session: Any, company_id: Any, date: str) -> str | None:
    state.period_lookups.append((company_id, date))
    return state.period

  async def create_journal_entry(_session: Any, _company_id: Any, _user_id: Any, input_: dict[str, Any], *_: Any, **__: Any) -> dict[str, Any]:
    state.inputs.append(input_)
    return {"id": "entry-1", **input_, "lines": input_["lines"]}

  monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  return state


def by_account(input_: dict[str, Any], account: str) -> list[dict[str, Any]]:
  return [line for line in input_["lines"] if line["account_number"] == account]


def side_sum(lines: list[dict[str, Any]], side: str) -> Decimal:
  """`Math.round(lines.reduce((t, l) => t + l[side], 0) * 100) / 100`."""
  total = 0.0
  for line in lines:
    total = total + to_double(line[side])
  return Decimal(repr(js_math_round(total * 100) / 100))


def make_invoice(**overrides: Any) -> dict[str, Any]:
  """invoice-entries.test.ts makeInvoice."""
  return {
    "id": "inv-1",
    "user_id": "user-1",
    "customer_id": "cust-1",
    "invoice_number": "1001",
    "invoice_date": "2024-06-15",
    "due_date": "2024-07-15",
    "currency": "SEK",
    "exchange_rate": None,
    "exchange_rate_date": None,
    "subtotal": 1000,
    "subtotal_sek": None,
    "vat_amount": 250,
    "vat_amount_sek": None,
    "total": 1250,
    "total_sek": None,
    "vat_treatment": "standard_25",
    "vat_rate": 25,
    "moms_ruta": "05",
    "status": "sent",
    "credited_invoice_id": None,
    "journal_entry_id": None,
    "payment_journal_entry_id": None,
    "document_type": "invoice",
    "items": [],
    **overrides,
  }


def make_item(**overrides: Any) -> dict[str, Any]:
  """invoice-entries.test.ts makeItem."""
  return {
    "id": "item-1",
    "invoice_id": "inv-1",
    "sort_order": 0,
    "description": "Service",
    "quantity": 1,
    "unit": "st",
    "unit_price": 1000,
    "line_total": 1000,
    "vat_rate": 25,
    "vat_amount": 250,
    **overrides,
  }
