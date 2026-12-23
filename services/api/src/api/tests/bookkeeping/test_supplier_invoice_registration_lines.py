"""Port of src/lib/bookkeeping/__tests__/supplier-invoice-registration-lines.test.ts.

The kontantmetoden year-end carry (#3440) books an open supplier invoice as its registration verifikat with
defer_accruals off: no accrual schedule exists under kontantmetoden, so a 17xx / 29xx balance would never dissolve. Every
other caller keeps the default, which defers.
"""

from decimal import Decimal as D
from typing import Any

import pytest
from api.bookkeeping.supplier_invoice_registration_lines import supplier_invoice_registration_lines, supplier_invoice_reverse_charge_account_conflict
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs, fake_vat_treatment_stubs
from api.tests.bookkeeping.supplier_fakes import treatment_deducts_input_vat
from api.tests.bookkeeping.vat_box_fakes import fake_vat_boxes
from api.tests.fixtures.accounted_rows import make_supplier_invoice
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.vat import service as vat

DESC = "Leverantörsfaktura LF-1 (ankomstnr 11)"


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_currency_owner_stubs(monkeypatch)
  fake_vat_treatment_stubs(monkeypatch)
  fake_vat_boxes(monkeypatch)
  fake_if_stubbed(monkeypatch, vat, "treatment_deducts_input_vat", treatment_deducts_input_vat)


def item(**over: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "supplier_invoice_id": "si-1",
    "sort_order": 0,
    "description": "Rad",
    "quantity": 1,
    "unit": "st",
    "unit_price": 1000,
    "line_total": 1000,
    "account_number": "5410",
    "vat_code": None,
    "vat_rate": D("0.25"),
    "vat_amount": 250,
    "reverse_charge_rate": None,
    "created_at": "2026-01-01T00:00:00Z",
    **over,
  }


def rc_item(account: str, **over: Any) -> dict[str, Any]:
  return item(account_number=account, vat_rate=0, vat_amount=0, reverse_charge_rate=D("0.25"), **over)


def rc_invoice(**over: Any) -> dict[str, Any]:
  return make_supplier_invoice(invoice_date="2026-11-22", subtotal=1000, vat_amount=0, total=1000, reverse_charge=True, vat_treatment="reverse_charge", **over)


INVOICE = make_supplier_invoice(
  supplier_invoice_number="LF-1",
  arrival_number=11,
  invoice_date="2026-11-20",
  subtotal=2400,
  vat_amount=562,
  total=2962,
  default_dimensions={"6": "P1"},
)
ITEMS = [
  item(id="a"),
  item(
    id="b",
    account_number="5420",
    line_total=1200,
    vat_amount=300,
    accrual_period_start="2026-12-01",
    accrual_period_end="2027-11-30",
    accrual_balance_account="1790",
    dimensions={"1": "K10"},
  ),
  item(id="c", account_number="6110", line_total=300, vat_rate=D("0.12"), vat_amount=36),
  item(id="d", line_total=-100, vat_amount=-25),
]


def total(lines: list[dict[str, Any]], side: str) -> D:
  return sum((line[side] for line in lines), D(0))


def on(lines: list[dict[str, Any]], *prefixes: str) -> list[dict[str, Any]]:
  return [line for line in lines if line["account_number"].startswith(prefixes)]


def sides(lines: list[dict[str, Any]]) -> list[tuple[str, D, D]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines]


class TestDeferAccruals:
  def test_defers_by_default_exactly_as_with_defer_accruals_true(self) -> None:
    by_default = supplier_invoice_registration_lines(INVOICE, ITEMS, "swedish_business", DESC, None)
    assert supplier_invoice_registration_lines(INVOICE, ITEMS, "swedish_business", DESC, None, defer_accruals=True) == by_default
    assert on(by_default, "1790")

  def test_books_a_periodiserad_row_on_its_own_cost_account_when_defer_accruals_is_false(self) -> None:
    deferred = supplier_invoice_registration_lines(INVOICE, ITEMS, "swedish_business", DESC, None)
    carried = supplier_invoice_registration_lines(INVOICE, ITEMS, "swedish_business", DESC, None, defer_accruals=False)
    assert on(carried, "17") == []
    [cost] = on(carried, "5420")
    assert (cost["debit_amount"], cost["credit_amount"], cost["dimensions"]) == (1200, 0, {"6": "P1", "1": "K10"})

    # Only the account moves: moms, 2440, the other rows and the totals stay.
    def rest(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
      return [line for line in lines if line["account_number"] not in ("1790", "5420")]

    assert rest(carried) == rest(deferred)
    assert total(carried, "debit_amount") == total(carried, "credit_amount") == total(deferred, "debit_amount")

  def test_groups_a_reverse_charge_row_on_its_own_account_when_defer_accruals_is_false(self) -> None:
    items = [rc_item("6540", accrual_period_start="2026-12-01", accrual_period_end="2027-05-31", accrual_balance_account="1790")]
    carried = supplier_invoice_registration_lines(rc_invoice(), items, "eu_business", DESC, {}, defer_accruals=False)
    assert on(carried, "17") == []
    assert [line["debit_amount"] for line in on(carried, "6540")] == [1000]
    # The fiktiv moms pair is unchanged by where the cost lands.
    deferred = supplier_invoice_registration_lines(rc_invoice(), items, "eu_business", DESC, {})
    assert on(carried, "26") == on(deferred, "26") != []
    assert total(carried, "debit_amount") == total(carried, "credit_amount")


class TestEuGoodsOrServices:
  """crm#1323: the kind followed the supplier type alone, so an EU supplier's goods booked the services basis (4535, ruta
  21). The invoice now says goods."""

  ITEMS = (rc_item("4010"),)

  def test_books_goods_on_4515_4598_ruta_20_with_the_same_fiktiv_moms(self) -> None:
    lines = supplier_invoice_registration_lines(rc_invoice(reverse_charge_kind="eu_goods"), self.ITEMS, "eu_business", DESC, {})
    assert sides(lines) == [("4010", 1000, 0), ("2645", 250, 0), ("2614", 0, 250), ("4515", 1000, 0), ("4598", 0, 1000), ("2440", 0, 1000)]

  def test_books_services_on_4535_4598_ruta_21_when_the_invoice_says_services_or_nothing_as_before(self) -> None:
    none = supplier_invoice_registration_lines(rc_invoice(reverse_charge_kind=None), self.ITEMS, "eu_business", DESC, {})
    assert supplier_invoice_registration_lines(rc_invoice(reverse_charge_kind="eu_services"), self.ITEMS, "eu_business", DESC, {}) == none
    assert [line["debit_amount"] for line in on(none, "4535")] == [1000]
    assert on(none, "4515") == []

  def test_ignores_the_kind_for_a_supplier_outside_the_eu_its_type_decides(self) -> None:
    lines = supplier_invoice_registration_lines(rc_invoice(reverse_charge_kind="eu_goods"), self.ITEMS, "non_eu_business", DESC, {})
    assert [line["debit_amount"] for line in on(lines, "4531")] == [1000]
    assert on(lines, "4515") == []


class TestSupplierInvoiceReverseChargeAccountConflict:
  """A reverse-charge line on an account that declares the purchase in a box of its own kept the basis pair beside it: 4545
  (ruta 50) with 4531/4598 (ruta 22), so one purchase was declared twice. The doors refuse such a line by this
  predicate."""

  CHART: dict[str, dict[str, Any]] = {
    "4010": {"default_vat_treatment": "import_goods", "default_vat_rate": D("0.25")},
    "4020": {"default_vat_treatment": "triangulation_eu_goods", "default_vat_rate": None},
    "5420": {"default_vat_treatment": "reverse_charge_eu_services", "default_vat_rate": 0},
    "6540": {"default_vat_treatment": "reverse_charge_eu_services", "default_vat_rate": D("0.25")},
  }

  @pytest.mark.parametrize(
    ("account", "conflict"),
    [
      ("4545", {"reason": "other_box", "box": "ruta50"}),
      ("4546", {"reason": "other_box", "box": "ruta50"}),
      ("4512", {"reason": "other_box", "box": "ruta37"}),
      ("4598", {"reason": "basis_offset"}),
      ("4010", {"reason": "other_box", "box": "ruta50"}),
      ("4020", {"reason": "other_box", "box": "ruta37"}),
      ("5420", {"reason": "no_rate"}),
    ],
  )
  def test_names_a_line_that_cannot_take_the_reverse_charge(self, account: str, conflict: dict[str, str]) -> None:
    answer = supplier_invoice_reverse_charge_account_conflict([rc_item("6110"), rc_item(account)], self.CHART)
    assert answer == {"index": 1, "account": account, "conflict": conflict}

  @pytest.mark.parametrize("account", ["6110", "6540", "4531", "4535", "4011", "1930", "3740"])
  def test_lets_the_others_take_it(self, account: str) -> None:
    assert supplier_invoice_reverse_charge_account_conflict([rc_item(account)], self.CHART) is None

  def test_books_4531_in_its_own_ruta_22_without_the_pair_and_6110_with_it_as_before(self) -> None:
    def accounts(account: str) -> list[str]:
      return [line["account_number"] for line in supplier_invoice_registration_lines(rc_invoice(), [rc_item(account)], "non_eu_business", DESC, {})]

    assert accounts("4531") == ["4531", "2645", "2614", "2440"]
    assert accounts("6110") == ["6110", "2645", "2614", "4531", "4598", "2440"]
