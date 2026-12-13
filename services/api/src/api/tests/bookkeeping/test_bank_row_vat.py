"""Port of src/lib/bookkeeping/__tests__/bank-row-vat.test.ts (13 cases).

One bank row, one reading of its moms, whichever of the category and the catalog template decided the booking. Each
used to write the moms itself; every case below runs through both."""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.booking_templates import BOOKING_TEMPLATES, build_mapping_result_from_template
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.reports.service import rutor_from_totals
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs
from api.tests.fixtures.accounted_rows import make_transaction
from api.tests.port_manifest import behind_pin

Line = tuple[str, float, float]

# The category's moms on a refund and under reverse charge is category-mapping.ts at f55bc8614 (bookkeeping.delta.18).
CATEGORY_HEAD = behind_pin("files", "src/lib/bookkeeping/category-mapping.ts", "the category writes a refund's moms and no moms on a reverse-charge sale")
TRANSACTION_ENTRIES_HEAD = behind_pin(
  "files", "src/lib/bookkeeping/transaction-entries.ts", "the moms taken back on a refund sits beside the debited business line"
)
RUTOR = "api.reports.service.rutor_from_totals (src/lib/reports/vat-declaration.ts, reports)"


@pytest.fixture(autouse=True)
def _owner_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_currency_owner_stubs(monkeypatch)


def posted(tx: dict[str, Any], result: Any) -> list[Line]:
  return sorted(
    ((line["account_number"], line["debit_amount"], line["credit_amount"]) for line in build_transaction_entry_lines(tx, result)), key=lambda line: line[0]
  )


def row(amount: float) -> dict[str, Any]:
  return make_transaction(amount=amount, currency="SEK", amount_sek=amount)


def catalog_sale(treatment: str) -> Any:
  return next(t for t in BOOKING_TEMPLATES if t["direction"] == "income" and t["vat_treatment"] == treatment)


REVENUE_OF = {"standard_25": "3001", "reduced_12": "3002", "reduced_6": "3003"}
OUTPUT_OF = {"standard_25": "2611", "reduced_12": "2621", "reduced_6": "2631"}

SALES = [
  pytest.param("standard_25", 1250, 1000, 250, id="standard_25"),
  pytest.param("reduced_12", 1120, 1000, 120, id="reduced_12"),
  pytest.param("reduced_6", 1060, 1000, 60, id="reduced_6"),
]


def _sorted(lines: list[Line]) -> list[Line]:
  return sorted(lines, key=lambda line: line[0])


@pytest.mark.parametrize(("treatment", "gross", "net", "vat"), SALES)
class TestASaleFromABankRow:
  def test_the_category_credits_net_revenue_and_output_vat(self, treatment: str, gross: int, net: int, vat: int) -> None:
    tx = row(gross)
    sale: list[Line] = [("1930", gross, 0), (OUTPUT_OF[treatment], 0, vat), (REVENUE_OF[treatment], 0, net)]
    assert posted(tx, build_mapping_result_from_category("income_services", tx, True, "aktiebolag", treatment)) == _sorted(sale)

  def test_the_catalog_template_credits_the_same(self, treatment: str, gross: int, net: int, vat: int) -> None:
    tx = row(gross)
    sale: list[Line] = [("1930", gross, 0), (OUTPUT_OF[treatment], 0, vat), (REVENUE_OF[treatment], 0, net)]
    assert posted(tx, build_mapping_result_from_template(catalog_sale(treatment), tx, "aktiebolag")) == _sorted(sale)

  @CATEGORY_HEAD
  @TRANSACTION_ENTRIES_HEAD
  def test_the_category_takes_it_back_on_a_refund(self, treatment: str, gross: int, net: int, vat: int) -> None:
    tx = row(-gross)
    refund: list[Line] = [("1930", 0, gross), (OUTPUT_OF[treatment], vat, 0), (REVENUE_OF[treatment], net, 0)]
    assert posted(tx, build_mapping_result_from_category("income_services", tx, True, "aktiebolag", treatment)) == _sorted(refund)


class TestAPurchaseFromABankRow:
  def test_the_category_and_the_catalog_template_debit_the_same_ingaende_moms(self) -> None:
    purchase: list[Line] = [("1930", 0, 1250), ("2641", 250, 0), ("6110", 1000, 0)]
    tx = row(-1250)
    catalog = next(t for t in BOOKING_TEMPLATES if t["id"] == "office_supplies_general")
    assert posted(tx, build_mapping_result_from_category("expense_office", tx, True, "aktiebolag", "standard_25")) == purchase
    assert posted(tx, build_mapping_result_from_template(catalog, tx, "aktiebolag")) == purchase


def _rutor_of(rows: list[tuple[dict[str, Any], Any]]) -> dict[str, Any]:
  totals: dict[str, dict[str, Any]] = {}
  for tx, result in rows:
    for account, debit, credit in posted(tx, result):
      total = totals.get(account, {"debit": 0, "credit": 0})
      totals[account] = {"debit": total["debit"] + debit, "credit": total["credit"] + credit}
  return rutor_from_totals(totals)


def _on_category(amount: float) -> tuple[dict[str, Any], Any]:
  tx = row(amount)
  return tx, build_mapping_result_from_category("income_services", tx, True, "aktiebolag", "standard_25")


def _on_catalog(amount: float) -> tuple[dict[str, Any], Any]:
  tx = row(amount)
  return tx, build_mapping_result_from_template(catalog_sale("standard_25"), tx, "aktiebolag")


def _boxes(rutor: dict[str, Any], *names: str) -> dict[str, Decimal]:
  return {name: Decimal(str(rutor[name])) for name in names}


class TestTheMomsdeklarationReadsTheSameSaleFromEitherSource:
  @pytest.mark.needs_stub(RUTOR)
  def test_ruta_05_and_ruta_10_of_a_sale(self) -> None:
    rutor = _rutor_of([_on_catalog(1250)])
    assert _boxes(rutor, "ruta05", "ruta10", "ruta49") == {"ruta05": 1000, "ruta10": 250, "ruta49": 250}
    assert rutor == _rutor_of([_on_category(1250)])

  @pytest.mark.needs_stub(RUTOR)
  def test_a_refund_comes_back_out_of_the_same_boxes(self) -> None:
    rutor = _rutor_of([_on_category(1250), _on_category(-250)])
    assert _boxes(rutor, "ruta05", "ruta10", "ruta49") == {"ruta05": 800, "ruta10": 200, "ruta49": 200}


class TestNoMomsWhereNoneIsDue:
  @CATEGORY_HEAD
  def test_a_sale_under_reverse_charge_books_no_moms_in_either_direction(self) -> None:
    for amount in (1250, -1250):
      tx = row(amount)
      lines = posted(tx, build_mapping_result_from_category("income_services", tx, True, "aktiebolag", "reverse_charge"))
      assert [account for account, _, _ in lines] == ["1930", "3308"]

  # The Swedish skills state no posting for this one: holding the set back on a category is the decision of
  # 2026-10-10 (crm#1136).
  def test_a_supplier_refund_under_reverse_charge_stays_gross_on_a_category(self) -> None:
    tx = row(1000)
    category = build_mapping_result_from_category("expense_software", tx, True, "aktiebolag", "reverse_charge")
    assert posted(tx, category) == [("1930", 1000, 0), ("5420", 0, 1000)]
