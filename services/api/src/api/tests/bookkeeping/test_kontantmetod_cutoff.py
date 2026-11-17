"""The pure cases of src/lib/core/bookkeeping/__tests__/kontantmetod-cutoff.test.ts (distributeOre,
buildCutoffLines, reverseLines, nextDay, cutoffCollectionsEqual, cutoffPreviewFingerprint, buildCutoffNote), line for
line. The collector and the marker inspection run against the database in test_kontantmetod_collect.py, the writer
(postKontantmetodCutoff) in test_kontantmetod_post.py."""

from dataclasses import replace
from typing import Any

import pytest
from api.bookkeeping.kontantmetod_cutoff import (
  VILANDE_INPUT_VAT_ACCOUNT,
  VILANDE_OUTPUT_VAT_ACCOUNTS,
  CutoffCollection,
  CutoffPayable,
  CutoffReceivable,
  build_cutoff_lines,
  build_cutoff_note,
  cutoff_collections_equal,
  cutoff_preview_fingerprint,
  distribute_ore,
  next_day,
  reverse_lines,
)
from api.money import round_ore_double


def total(lines: list[dict[str, Any]]) -> dict[str, float]:
  debit = 0.0
  credit = 0.0
  for line in lines:
    debit += line["debit_amount"]
    credit += line["credit_amount"]
  return {"debit": round_ore_double(debit), "credit": round_ore_double(credit)}


def receivable(**over: Any) -> CutoffReceivable:
  return replace(CutoffReceivable(id="inv-1", reference="F-1", vat_treatment="standard_25", outstanding=1250, vat=250), **over)


def payable(**over: Any) -> CutoffPayable:
  return replace(CutoffPayable(id="si-1", reference="L-1", outstanding=1250, vat=250, net_by_account=[{"account": "5410", "amount": 1000}]), **over)


def find(lines: list[dict[str, Any]], account: str) -> dict[str, Any] | None:
  return next((l for l in lines if l["account_number"] == account), None)


class TestDistributeOre:
  def test_splits_exactly_with_no_ore_lost_or_invented(self) -> None:
    parts = distribute_ore(100, [1, 1, 1])
    assert sum(parts) == 100
    assert parts == [34, 33, 33]

  def test_weights_proportionally(self) -> None:
    assert distribute_ore(1000, [3, 1]) == [750, 250]

  def test_handles_degenerate_input_without_emitting_nan(self) -> None:
    assert distribute_ore(500, [0, 0]) == [500, 0]
    assert distribute_ore(500, []) == []
    assert distribute_ore(500, [7]) == [500]

  def test_preserves_the_sign_of_a_credit_amount(self) -> None:
    assert distribute_ore(-100, [1, 1, 1]) == [-34, -33, -33]


class TestBuildCutoffLinesFordringar:
  def test_books_the_receivable_against_revenue_and_vilande_output_moms(self) -> None:
    lines = build_cutoff_lines([receivable()], [], "aktiebolag").receivable_lines
    debit = next(l for l in lines if l["debit_amount"] > 0)
    assert (debit["account_number"], debit["debit_amount"]) == ("1510", 1250)
    assert find(lines, "2618")["credit_amount"] == 250  # type: ignore[index]
    assert find(lines, "2611") is None
    assert find(lines, "3001")["credit_amount"] == 1000  # type: ignore[index]

  def test_balances(self) -> None:
    lines = build_cutoff_lines(
      [
        receivable(id="a", outstanding=1250, vat=250),
        receivable(id="b", outstanding=560, vat=60, vat_treatment="reduced_12"),
        receivable(id="c", outstanding=106, vat=6, vat_treatment="reduced_6"),
      ],
      [],
      "aktiebolag",
    ).receivable_lines
    totals = total(lines)
    assert totals["debit"] == totals["credit"] == 1916

  def test_balances_on_amounts_that_do_not_divide_evenly(self) -> None:
    totals = total(build_cutoff_lines([receivable(outstanding=1000.01, vat=200.003)], [], "aktiebolag").receivable_lines)
    assert totals["debit"] == totals["credit"]

  def test_uses_one_vilande_account_per_rate(self) -> None:
    lines = build_cutoff_lines(
      [receivable(id="a", vat_treatment="standard_25"), receivable(id="b", outstanding=1120, vat=120, vat_treatment="reduced_12")], [], "aktiebolag"
    ).receivable_lines
    assert find(lines, VILANDE_OUTPUT_VAT_ACCOUNTS["standard_25"]) is not None
    assert find(lines, VILANDE_OUTPUT_VAT_ACCOUNTS["reduced_12"]) is not None

  def test_treats_a_zero_moms_treatment_as_pure_revenue(self) -> None:
    lines = build_cutoff_lines([receivable(vat_treatment="export", outstanding=5000, vat=0)], [], "aktiebolag").receivable_lines
    assert not any(l["account_number"].startswith("26") for l in lines)
    assert find(lines, "3305")["credit_amount"] == 5000  # type: ignore[index]
    totals = total(lines)
    assert totals["debit"] == totals["credit"]

  def test_splits_goods_delivered_abroad_from_services_on_the_same_treatment(self) -> None:
    lines = build_cutoff_lines(
      [
        receivable(id="inv-goods", vat_treatment="export", goods_delivery_country="NO", outstanding=5000, vat=0),
        receivable(id="inv-svc", vat_treatment="export", outstanding=2000, vat=0),
      ],
      [],
      "aktiebolag",
    ).receivable_lines
    assert find(lines, "3105")["credit_amount"] == 5000  # type: ignore[index]
    assert find(lines, "3305")["credit_amount"] == 2000  # type: ignore[index]
    totals = total(lines)
    assert totals["debit"] == totals["credit"]

  def test_still_balances_if_a_stray_moms_amount_reaches_build_cutoff_lines_directly(self) -> None:
    lines = build_cutoff_lines([receivable(vat_treatment="export", outstanding=5000, vat=100)], [], "aktiebolag").receivable_lines
    totals = total(lines)
    assert totals["debit"] == totals["credit"]
    assert not any(l["account_number"].startswith("26") for l in lines)

  def test_emits_nothing_when_there_is_nothing_outstanding(self) -> None:
    assert build_cutoff_lines([], [], "aktiebolag").receivable_lines == []
    assert build_cutoff_lines([receivable(outstanding=0, vat=0)], [], "aktiebolag").receivable_lines == []


class TestBuildCutoffLinesSkulder:
  def test_books_the_payable_against_expense_and_vilande_input_moms(self) -> None:
    lines = build_cutoff_lines([], [payable()], "aktiebolag").payable_lines
    credit = next(l for l in lines if l["credit_amount"] > 0)
    assert (credit["account_number"], credit["credit_amount"]) == ("2440", 1250)
    assert find(lines, VILANDE_INPUT_VAT_ACCOUNT)["debit_amount"] == 250  # type: ignore[index]
    assert find(lines, "2641") is None
    assert find(lines, "5410")["debit_amount"] == 1000  # type: ignore[index]

  def test_splits_the_net_across_several_expense_accounts_and_still_balances(self) -> None:
    lines = build_cutoff_lines(
      [], [payable(net_by_account=[{"account": "5410", "amount": 700}, {"account": "6110", "amount": 300}])], "aktiebolag"
    ).payable_lines
    totals = total(lines)
    assert totals["debit"] == totals["credit"]
    assert find(lines, "5410")["debit_amount"] == 700  # type: ignore[index]
    assert find(lines, "6110")["debit_amount"] == 300  # type: ignore[index]

  def test_balances_when_the_account_split_cannot_divide_evenly(self) -> None:
    lines = build_cutoff_lines(
      [],
      [
        payable(
          outstanding=100.01, vat=0, net_by_account=[{"account": "5410", "amount": 1}, {"account": "6110", "amount": 1}, {"account": "6210", "amount": 1}]
        )
      ],
      "aktiebolag",
    ).payable_lines
    totals = total(lines)
    assert totals["debit"] == totals["credit"]
    assert totals["credit"] == 100.01

  def test_falls_back_to_a_generic_expense_account_when_item_detail_is_missing(self) -> None:
    lines = build_cutoff_lines([], [payable(net_by_account=[])], "aktiebolag").payable_lines
    assert find(lines, "6990")["debit_amount"] == 1000  # type: ignore[index]
    totals = total(lines)
    assert totals["debit"] == totals["credit"]

  def test_books_customer_and_supplier_credit_notes_with_opposite_polarity(self) -> None:
    lines = build_cutoff_lines([receivable(outstanding=-1250, vat=-250)], [payable(outstanding=-1250, vat=-250)], "aktiebolag")
    assert (find(lines.receivable_lines, "1510")["debit_amount"], find(lines.receivable_lines, "1510")["credit_amount"]) == (0, 1250)  # type: ignore[index]
    assert (find(lines.receivable_lines, "3001")["debit_amount"], find(lines.receivable_lines, "3001")["credit_amount"]) == (1000, 0)  # type: ignore[index]
    assert (find(lines.payable_lines, "2440")["debit_amount"], find(lines.payable_lines, "2440")["credit_amount"]) == (1250, 0)  # type: ignore[index]
    assert (find(lines.payable_lines, "5410")["debit_amount"], find(lines.payable_lines, "5410")["credit_amount"]) == (0, 1000)  # type: ignore[index]
    assert total(lines.receivable_lines) == {"debit": 1250, "credit": 1250}
    assert total(lines.payable_lines) == {"debit": 1250, "credit": 1250}


class TestReverseLines:
  def test_swaps_every_debit_and_credit_so_the_vandning_nets_to_zero(self) -> None:
    lines = build_cutoff_lines([receivable()], [], "aktiebolag").receivable_lines
    reversed_ = reverse_lines(lines)
    original, back = total(lines), total(reversed_)
    assert back["debit"] == original["credit"]
    assert back["credit"] == original["debit"]
    net = sum(l["debit_amount"] - l["credit_amount"] for l in [*lines, *reversed_] if l["account_number"] == "1510")
    assert net == 0

  def test_labels_the_reversal_so_the_verifikat_is_self_explanatory(self) -> None:
    assert reverse_lines([{"account_number": "1510", "debit_amount": 10, "credit_amount": 0, "line_description": "X"}])[0]["line_description"] == "Vändning: X"


class TestNextDay:
  def test_rolls_over_year_end(self) -> None:
    assert next_day("2026-12-31") == "2027-01-01"

  def test_handles_a_broken_fiscal_year_and_a_leap_day(self) -> None:
    assert next_day("2026-06-30") == "2026-07-01"
    assert next_day("2028-02-28") == "2028-02-29"


class TestCutoffSnapshot:
  def test_treats_collection_order_as_irrelevant_but_catches_changed_source_data(self) -> None:
    first = CutoffCollection(
      receivables=[receivable(id="b"), receivable(id="a")],
      payables=[payable(id="p")],
      unknown_vat_treatment=[],
      stray_vat_on_zero_rate=[],
      undated_settlements=["F-9", "F-8"],
    )
    reordered = replace(first, receivables=list(reversed(first.receivables)), undated_settlements=list(reversed(first.undated_settlements)))
    assert cutoff_collections_equal(first, reordered) is True
    assert cutoff_collections_equal(first, replace(reordered, receivables=[receivable(id="a", outstanding=1300), receivable(id="b")])) is False
    assert cutoff_collections_equal(first, replace(reordered, undated_settlements=["F-9"])) is False

  def test_fingerprints_the_exact_preview_and_all_derivation_inputs_canonically(self) -> None:
    first = CutoffCollection(
      receivables=[receivable(id="b"), receivable(id="a")],
      payables=[payable(id="p")],
      unknown_vat_treatment=[],
      stray_vat_on_zero_rate=[],
      undated_settlements=[],
    )
    reordered = replace(first, receivables=list(reversed(first.receivables)))

    def fingerprint(collection: CutoffCollection, entity_type: str, period_end: str) -> str:
      lines = build_cutoff_lines(collection.receivables, collection.payables, entity_type)
      return cutoff_preview_fingerprint(collection=collection, lines=lines, entity_type=entity_type, period_end=period_end)

    reference = fingerprint(first, "aktiebolag", "2026-12-31")
    assert fingerprint(reordered, "aktiebolag", "2026-12-31") == reference
    assert fingerprint(first, "enskild_firma", "2026-12-31") != reference
    assert fingerprint(first, "aktiebolag", "2027-06-30") != reference


class TestBuildCutoffNote:
  """BFL 5 kap 6-7 §: traceability."""

  def test_names_the_invoices_an_aggregate_verifikat_covers(self) -> None:
    assert build_cutoff_note("Kundfordringar", ["F-1", "F-2"]) == "Kundfordringar (2 st): F-1, F-2"

  def test_truncates_a_long_list_to_a_pointer_rather_than_an_unbounded_note(self) -> None:
    note = build_cutoff_note("Kundfordringar", [f"F-{i + 1}" for i in range(60)])
    assert "(60 st)" in note
    assert "och 10 till" in note

  def test_is_explicit_when_no_invoice_numbers_exist(self) -> None:
    assert build_cutoff_note("Skulder", ["", "  "]) == "Skulder: inga fakturanummer registrerade"


class TestBuildCutoffLinesOmvandBetalningsskyldighet:
  def test_books_the_complete_self_assessed_pair_and_declaration_basis_at_year_end(self) -> None:
    lines = build_cutoff_lines(
      [],
      [
        payable(
          outstanding=1000,
          vat=0,
          reverse_charge=True,
          reverse_charge_groups=[{"rate": 0.25, "base": 1000, "nonBasisBase": 1000, "supplierType": "eu_business"}],
          net_by_account=[{"account": "6540", "amount": 1000}],
        )
      ],
      "aktiebolag",
    ).payable_lines
    assert find(lines, VILANDE_INPUT_VAT_ACCOUNT) is None
    assert find(lines, "2645")["debit_amount"] == 250  # type: ignore[index]
    assert find(lines, "2614")["credit_amount"] == 250  # type: ignore[index]
    assert find(lines, "4535")["debit_amount"] == 1000  # type: ignore[index]
    assert find(lines, "4598")["credit_amount"] == 1000  # type: ignore[index]
    assert find(lines, "6540")["debit_amount"] == 1000  # type: ignore[index]
    assert find(lines, "2440")["credit_amount"] == 1000  # type: ignore[index]
    totals = total(lines)
    assert totals["debit"] == totals["credit"]
    # The grundbok text of the fiktiv pair, as vat-entries.ts prints it.
    assert find(lines, "2645")["line_description"] == "Fiktiv ingående moms 25% (omvänd skattskyldighet)"  # type: ignore[index]
    assert find(lines, "4535")["line_description"] == "Inköp tjänster annat EU-land 25% (basbelopp omvänd skattskyldighet)"  # type: ignore[index]

  def test_still_books_vilande_moms_for_ordinary_non_rc_supplier_invoices(self) -> None:
    lines = build_cutoff_lines([], [payable(reverse_charge=False)], "aktiebolag").payable_lines
    assert find(lines, VILANDE_INPUT_VAT_ACCOUNT)["debit_amount"] == 250  # type: ignore[index]


@pytest.mark.parametrize(("rate", "pct"), [(0.25, "25"), (0.12, "12"), (0.06, "6")])
def test_the_fiktiv_moms_label_prints_the_rate_as_js_does(rate: float, pct: str) -> None:
  lines = build_cutoff_lines(
    [],
    [
      payable(
        outstanding=100, vat=0, reverse_charge=True, reverse_charge_groups=[{"rate": rate, "base": 100, "nonBasisBase": 100, "supplierType": "non_eu_business"}]
      )
    ],
    "aktiebolag",
  ).payable_lines
  assert any(l["line_description"] == f"Fiktiv ingående moms {pct}% (omvänd skattskyldighet)" for l in lines)
