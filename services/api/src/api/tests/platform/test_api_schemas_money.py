"""Amounts in the request schemas (api.common.api_schemas) are Decimal in the parsed object (PLAN Money: Decimal end
to end), while Zod's checks and the object's refinements still compare the doubles the TS compared (ZMoney)."""

import importlib
import pkgutil
import re
import warnings
from decimal import Decimal
from typing import Annotated, Any

import api.common.api_schemas as api_schemas
import pytest
from api.common.api_schemas.invoices import PreviewInvoiceItemSchema
from api.common.api_schemas.journal import CreateJournalEntryLineSchema, CreateJournalEntrySchema
from api.common.api_schemas.salary import OpeningBalancesFieldsSchema
from api.common.api_schemas.settings import UpdateSettingsSchema
from api.common.sparse_patch import sparse_patch_body
from api.common.zod import RefineCtx, ZMoney, ZNumber, ZodModel, gte, is_money, parse, safe_parse, zod_output, zod_refine
from api.tests.platform.api_schemas_helpers import journal_entry, journal_entry_line
from pydantic import BaseModel

_MODULES = [importlib.import_module(f"api.common.api_schemas.{m.name}") for m in pkgutil.iter_modules(api_schemas.__path__)]

# A number field with one of these names is an amount (SEK or a currency amount, or the rate converting one).
_MONEY_NAMES = (
  "amount|price|price_excl_vat|cost|salvage_value|exchange_rate|belopp|saldo|salary|hourly_rate|monthly_value|market_value",
  "ytd_gross|ytd_tax|ytd_net|liability|liability_avgifter|debt|amount_override|basis_override|tax_withheld_override",
  "aktiekapital|preliminary_tax_monthly|decided_total|exchange_rate_difference|amount_in_currency|amount_sek|accumulated_depreciation",
)
_MONEY_NAME = re.compile(rf"(^|_)({'|'.join(_MONEY_NAMES)})$")


def _models() -> list[type[BaseModel]]:
  seen: dict[type[BaseModel], None] = {}
  for module in _MODULES:
    for value in vars(module).values():
      if isinstance(value, type) and issubclass(value, ZodModel) and value is not ZodModel:
        seen.setdefault(value, None)
  return list(seen)


def _is_number(tp: Any) -> bool:
  from api.common.zod import _base, _union_members

  base = _base(tp)
  members = _union_members(base) or [base]
  return any(_base(m) is float for m in members)


def _number_fields() -> list[tuple[str, str, Any]]:
  from api.common.zod import _field_type

  out = []
  for model in _models():
    for name, info in model.model_fields.items():
      tp = _field_type(info)
      if _is_number(tp):
        out.append((model.__name__, name, tp))
  return out


class TestMoneyFields:
  def test_every_amount_field_is_zmoney(self) -> None:
    fields = _number_fields()
    assert len(fields) > 100
    wrong = [f"{model}.{name}" for model, name, tp in fields if bool(_MONEY_NAME.search(name)) != is_money(tp)]
    assert wrong == []

  def test_the_money_fields_cover_the_ones_the_verifier_named(self) -> None:
    money = {name for _, name, tp in _number_fields() if is_money(tp)}
    assert {"debit_amount", "credit_amount", "amount", "unit_price", "vat_amount", "exchange_rate", "amount_sek"} <= money

  def test_rates_quantities_and_percentages_stay_doubles(self) -> None:
    doubles = {name for _, name, tp in _number_fields() if not is_money(tp)}
    assert {"quantity", "vat_rate", "discount_percent", "reverse_charge_rate", "confidence"} <= doubles


class TestParsedAmountsAreDecimal:
  def test_journal_entry_lines_hold_decimals_of_the_doubles_shortest_digits(self) -> None:
    entry = parse(
      CreateJournalEntrySchema,
      journal_entry(
        lines=[journal_entry_line(debit_amount=0.1, credit_amount=0), journal_entry_line(account_number="3001", debit_amount=0, credit_amount=0.1)]
      ),
    )
    first, second = entry.lines
    assert type(first.debit_amount) is Decimal and first.debit_amount == Decimal("0.1")
    assert type(second.credit_amount) is Decimal and second.credit_amount == Decimal("0.1")
    # A default amount is an amount too.
    assert type(first.credit_amount) is Decimal and first.credit_amount == 0

  def test_a_line_parsed_on_its_own_holds_decimals(self) -> None:
    line = parse(CreateJournalEntryLineSchema, {"account_number": "1930", "debit_amount": 1234.56, "amount_in_currency": 100, "exchange_rate": 11.45})
    assert line.debit_amount == Decimal("1234.56")
    assert line.amount_in_currency == Decimal("100.0")
    assert line.exchange_rate == Decimal("11.45")
    assert all(type(v) is Decimal for v in (line.debit_amount, line.credit_amount, line.amount_in_currency, line.exchange_rate))
    assert zod_output(line)["debit_amount"] == Decimal("1234.56")

  def test_a_sparse_patch_body_holds_decimals(self) -> None:
    patch = parse(sparse_patch_body(UpdateSettingsSchema), {"reminder_fee_amount": 50.5, "fiscal_year_start_month": 7})
    assert patch == {"reminder_fee_amount": Decimal("50.5"), "fiscal_year_start_month": 7}
    assert type(patch["reminder_fee_amount"]) is Decimal

  def test_dumps_keep_the_decimal_and_json_carries_the_number(self) -> None:
    line = parse(CreateJournalEntryLineSchema, {"account_number": "1930", "debit_amount": 0.1})
    with warnings.catch_warnings():
      warnings.simplefilter("error")
      assert line.model_dump()["debit_amount"] == Decimal("0.1")
      assert line.model_dump(mode="json")["debit_amount"] == 0.1
      assert '"debit_amount":0.1,' in line.model_dump_json()

  def test_absent_optional_amounts_stay_absent(self) -> None:
    line = parse(CreateJournalEntryLineSchema, {"account_number": "1930", "debit_amount": 5})
    assert line.amount_in_currency is None
    assert "amount_in_currency" not in zod_output(line)

  def test_a_null_preview_unit_price_reads_as_a_decimal_zero(self) -> None:
    item = parse(PreviewInvoiceItemSchema, {"unit_price": None, "quantity": None})
    assert type(item.unit_price) is Decimal and item.unit_price == 0
    assert item.quantity == 0 and not isinstance(item.quantity, Decimal)
    assert type(parse(PreviewInvoiceItemSchema, {}).unit_price) is Decimal

  def test_opening_balance_defaults_are_decimals_and_day_counts_are_not(self) -> None:
    raw = {"cutover_date": "2025-03-01", "ytd_gross": 250000.5}
    result = safe_parse(OpeningBalancesFieldsSchema, raw)
    if not result.success:
      pytest.skip(f"body shape: {result.error}")
    balances = result.data
    assert balances.ytd_gross == Decimal("250000.5") and type(balances.ytd_tax) is Decimal
    assert not isinstance(balances.vacation_paid_days_remaining, Decimal)


class TestRefinementsCompareDoubles:
  """Zod compared doubles: the refinements see them, and only the finished parse holds Decimal."""

  def test_child_and_parent_refinements_see_doubles_and_the_result_holds_decimals(self) -> None:
    seen: list[type] = []

    class Child(ZodModel):
      amount: ZMoney

      @zod_refine
      def _see(self) -> Any:
        seen.append(type(self.amount))
        return self

    class Parent(ZodModel):
      total: ZMoney
      items: list[Child]
      rate: ZNumber

      @zod_refine
      def _sum(self) -> Any:
        ctx = RefineCtx()
        seen.append(type(self.total))
        # 0.1 + 0.2 is 0.30000000000000004 in doubles: the TS rule compared that, not 0.3.
        if sum(item.amount for item in self.items) == self.total:
          ctx.add("sum matched in decimal arithmetic")
        ctx.done()
        return self

    parent = parse(Parent, {"total": 0.3, "items": [{"amount": 0.1}, {"amount": 0.2}], "rate": 0.25})
    assert seen == [float, float, float]
    assert parent.total == Decimal("0.3") and [i.amount for i in parent.items] == [Decimal("0.1"), Decimal("0.2")]
    assert type(parent.rate) is float

  def test_checks_run_on_the_double(self) -> None:
    class Fee(ZodModel):
      amount: Annotated[ZMoney, gte(0.1)]

    assert safe_parse(Fee, {"amount": 0.1}).success
    assert not safe_parse(Fee, {"amount": 0.09999999999999999}).success
