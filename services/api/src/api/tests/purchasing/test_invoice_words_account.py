"""Port of src/lib/categories/__tests__/invoice-words-account.test.ts (13 cases)."""

from typing import Any

from api.agent.service import cost_account_for
from api.supplier_invoices.invoice_words_account import account_for_invoice_words, accounts_moved_by_invoice_words, reading_lines_for_words
from api.supplier_invoices.propose_purchase_category import PurchaseCategoryLineInput, category_of_line
from api.supplier_invoices.purchase_categories import PurchaseCategoryCode

VEHICLE_TAX: PurchaseCategoryCode = "expense.vehicle.insurance_tax"
CONGESTION: PurchaseCategoryCode = "expense.vehicle.congestion_tax"


def line(description: str, line_total: Any = 100) -> PurchaseCategoryLineInput:
  return {"description": description, "lineTotal": line_total}


class TestAccountForInvoiceWords:
  def test_moves_a_trangselskatt_supplier_account_to_fordonsskatt_when_the_invoice_says_so(self) -> None:
    assert account_for_invoice_words("5616", [line("Fordonsskatt ABC123 2027")], VEHICLE_TAX) == "5612"
    assert account_for_invoice_words("5612", [line("Trängselskatt Göteborg")], CONGESTION) == "5616"

  def test_keeps_the_supplier_account_when_the_words_name_what_it_already_books(self) -> None:
    assert account_for_invoice_words("5616", [line("Trängselskatt Stockholm oktober")], CONGESTION) == "5616"
    assert account_for_invoice_words("5612", [line("Fordonsskatt ABC123")], VEHICLE_TAX) == "5612"

  def test_reads_vagskatt_as_fordonsskatt(self) -> None:
    assert category_of_line("Vägskatt ABC123") == VEHICLE_TAX
    assert account_for_invoice_words("5616", [line("Vägskatt")], VEHICLE_TAX) == "5612"

  def test_never_overrules_the_item_category_when_it_is_not_what_the_lines_name(self) -> None:
    assert account_for_invoice_words("5616", [line("Fordonsskatt")], CONGESTION) == "5616"
    assert account_for_invoice_words("6212", [line("Bredband 1000/1000")], "expense.telecom.mobile") == "6212"
    assert account_for_invoice_words("5616", [line("Fordonsskatt")], None) == "5616"

  def test_moves_to_the_account_the_inkorg_books_for_the_category(self) -> None:
    assert account_for_invoice_words("5626", [line("Fordonsskatt")], VEHICLE_TAX) == cost_account_for(VEHICLE_TAX, None, "5626")
    assert account_for_invoice_words("6212", [line("Bredband 1000/1000")], "expense.telecom.internet") == "6230"

  def test_never_moves_to_another_kind_of_purchase_goods_bought_to_sell_stay_on_their_account(self) -> None:
    assert account_for_invoice_words("4010", [line("iPhone 15 Pro 128 GB", 5000)], "expense.equipment.hardware") == "4010"
    assert account_for_invoice_words("6540", [line("Fordonsskatt")], VEHICLE_TAX) == "6540"

  def test_never_moves_out_of_the_accounts_kontogrupp(self) -> None:
    # Hyra av datorer is not a purchase of one.
    assert account_for_invoice_words("5250", [line("MacBook Pro månadsavgift")], "expense.equipment.hardware") == "5250"
    # A reseller's goods are not production material.
    assert account_for_invoice_words("4010", [line("Garn merinoull")], "expense.goods.materials") == "4010"
    assert account_for_invoice_words("4075", [line("Tyg bomull")], "expense.goods.materials") == "4075"
    # Deductible representation is not turned into staff representation.
    assert account_for_invoice_words("6071", [line("Personalfest")], "expense.representation.staff") == "6071"
    # Fastighet is not lokal.
    assert account_for_invoice_words("5130", [line("Elförbrukning november")], "expense.premises.electricity") == "5130"

  def test_keeps_a_companys_own_sub_account_mapped_main_account_or_not(self) -> None:
    assert account_for_invoice_words("5617", [line("Fordonsskatt")], VEHICLE_TAX) == "5617"
    assert account_for_invoice_words("5421", [line("Programlicens")], "expense.software.licence") == "5421"

  def test_keeps_the_account_when_the_lines_name_nothing_or_nothing_carries_most_of_the_invoice(self) -> None:
    assert account_for_invoice_words("5616", [line("Avgift")], VEHICLE_TAX) == "5616"
    assert account_for_invoice_words("5616", [], VEHICLE_TAX) == "5616"
    assert account_for_invoice_words("5616", None, VEHICLE_TAX) == "5616"
    assert account_for_invoice_words("5616", [line("Fordonsskatt", 50), line("Okänd rad", 50)], VEHICLE_TAX) == "5616"


class TestAccountsMovedByInvoiceWords:
  def test_lists_every_account_of_the_named_group_the_words_move_and_where_to(self) -> None:
    moved = accounts_moved_by_invoice_words([line("Fordonsskatt ABC123")], VEHICLE_TAX)
    assert moved["5616"] == "5612"
    assert moved["5611"] == "5612"
    # What already books the named category, and other groups, are not listed.
    assert moved.keys().isdisjoint({"5612", "5622", "6540"})

  def test_agrees_with_account_for_invoice_words_on_every_account_it_lists(self) -> None:
    lines = [line("Trängselskatt Stockholm")]
    moved = accounts_moved_by_invoice_words(lines, CONGESTION)
    assert moved
    for source, to in moved.items():
      assert account_for_invoice_words(source, lines, CONGESTION) == to

  def test_is_empty_when_the_lines_name_nothing_or_another_category_than_the_items(self) -> None:
    assert accounts_moved_by_invoice_words([line("Avgift")], VEHICLE_TAX) == {}
    assert accounts_moved_by_invoice_words(None, VEHICLE_TAX) == {}
    assert accounts_moved_by_invoice_words([line("Fordonsskatt")], CONGESTION) == {}


class TestReadingLinesForWords:
  def test_reads_both_spellings_of_the_line_total_and_drops_what_is_not_text_or_a_number(self) -> None:
    items = [{"description": "Fordonsskatt", "lineTotal": 10}, {"description": "Tull", "line_total": 5}, {"description": 7}]
    assert reading_lines_for_words({"lineItems": items}) == [
      {"description": "Fordonsskatt", "lineTotal": 10},
      {"description": "Tull", "lineTotal": 5},
      {"description": None, "lineTotal": None},
    ]
    assert reading_lines_for_words(None) == []
