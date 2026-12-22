"""The pure cases of src/lib/core/bookkeeping/__tests__/kontantmetod-cutoff.test.ts, line for line: distributeOre,
buildCutoffLines, reverseLines, nextDay, cutoffPreviewFingerprint, buildCutoffNote, the per-invoice carry lines and
plans (#3440), isCarryClearingVerifikat, the correction lines of a payment booked before the cut-off, the manual carries
and carryBusinessEventFacts. The collector, the assessment and the marker inspection run against the database in
test_kontantmetod_collect.py, the writer (postKontantmetodCutoff) in test_kontantmetod_post.py.

The per-invoice cases wait for kontantmetod-cutoff.ts at the pin (bookkeeping.delta.27, behind_pin): the port at the
previous pin posts the aggregate pair with its vändning."""

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from api.bookkeeping import kontantmetod_cutoff
from api.bookkeeping.invoice_lines import build_credit_note_lines, build_invoice_registration_lines, header_to_sek_or_throw
from api.bookkeeping.kontantmetod_cutoff import (
  KONTANTMETOD_CUTOFF_DESCRIPTIONS,
  VILANDE_INPUT_VAT_ACCOUNT,
  VILANDE_OUTPUT_VAT_ACCOUNTS,
  CutoffCollection,
  CutoffPayable,
  CutoffReceivable,
  build_cutoff_lines,
  build_cutoff_note,
  cutoff_preview_fingerprint,
  distribute_ore,
  next_day,
  reverse_lines,
)
from api.bookkeeping.supplier_invoice_registration_lines import supplier_invoice_registration_lines
from api.money import round_ore_double
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.fixtures.accounted_rows import make_invoice, make_supplier_invoice
from api.tests.port_manifest import behind_pin

# The head module, untyped: the port at the previous pin has none of the per-invoice names.
cutoff: Any = kontantmetod_cutoff

per_invoice_at_pin = behind_pin("files", "src/lib/core/bookkeeping/kontantmetod-cutoff.ts", "one carry verifikat per invoice, no vändning (#3440)")
basis_kind_at_pin = behind_pin("files", "src/lib/core/bookkeeping/kontantmetod-cutoff.ts", "reverseChargeGroups carry the basis box (kind), crm#1323")


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_supplier_owner_stubs(monkeypatch)


@behind_pin("files", "src/lib/core/bookkeeping/year-end-service.ts", "the readiness check still reads the suspension switch")
def test_the_interim_suspension_is_gone() -> None:
  """kontantmetod-cutoff-suspension.ts is deleted upstream with the per-invoice carry (#3440): the switch goes with its
  last reader, the year-end readiness check."""
  assert not [name for name in dir(kontantmetod_cutoff) if "suspended" in name.lower()]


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

  def test_books_an_unpaid_domestic_reverse_charge_invoice_on_3231_with_no_moms(self) -> None:
    # crm#1007: construction services under omvänd betalningsskyldighet, ruta 41 revenue.
    lines = build_cutoff_lines(
      [receivable(id="inv-bygg", vat_treatment="reverse_charge_domestic", outstanding=8000, vat=0)], [], "enskild_firma"
    ).receivable_lines
    assert find(lines, "3231")["credit_amount"] == 8000  # type: ignore[index]
    assert find(lines, "1510")["debit_amount"] == 8000  # type: ignore[index]
    assert not any(l["account_number"].startswith("26") for l in lines)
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

    def fingerprint(collection: CutoffCollection) -> str:
      lines = build_cutoff_lines(collection.receivables, collection.payables, "aktiebolag")
      return cutoff_preview_fingerprint(collection=collection, lines=lines, entity_type="aktiebolag", period_end="2026-12-31")

    assert fingerprint(reordered) == fingerprint(first)
    assert fingerprint(replace(reordered, receivables=[receivable(id="a", outstanding=1300), receivable(id="b")])) != fingerprint(first)
    # The disclosure is part of what the approver saw: a preview whose assumed invoices changed is stale even when the
    # lines did not move.
    assert fingerprint(replace(reordered, undated_settlements=["F-9"])) != fingerprint(first)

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
  @basis_kind_at_pin
  def test_books_the_complete_self_assessed_pair_and_declaration_basis_at_year_end(self) -> None:
    lines = build_cutoff_lines(
      [],
      [
        payable(
          outstanding=1000,
          vat=0,
          reverse_charge=True,
          reverse_charge_groups=[{"rate": 0.25, "base": 1000, "nonBasisBase": 1000, "kind": "eu_services"}],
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


@basis_kind_at_pin
@pytest.mark.parametrize(("rate", "pct"), [(0.25, "25"), (0.12, "12"), (0.06, "6")])
def test_the_fiktiv_moms_label_prints_the_rate_as_js_does(rate: float, pct: str) -> None:
  lines = build_cutoff_lines(
    [],
    [payable(outstanding=100, vat=0, reverse_charge=True, reverse_charge_groups=[{"rate": rate, "base": 100, "nonBasisBase": 100, "kind": "non_eu_services"}])],
    "aktiebolag",
  ).payable_lines
  assert any(l["line_description"] == f"Fiktiv ingående moms {pct}% (omvänd skattskyldighet)" for l in lines)


# ── Per-invoice årsomföring (#3440) ────────────────────────────────────────────────────────────────────────────────


def customer_item(**over: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "inv-1",
    "sort_order": 0,
    "description": "Konsulttjänst",
    "quantity": 1,
    "unit": "st",
    "unit_price": 1000,
    "line_total": 1000,
    "vat_rate": 25,
    "vat_amount": 250,
    **over,
  }


def supplier_item(**over: Any) -> dict[str, Any]:
  return {
    "id": "si-item-1",
    "supplier_invoice_id": "si-1",
    "sort_order": 0,
    "description": "Rad",
    "quantity": 1,
    "unit": "st",
    "unit_price": 400,
    "line_total": 400,
    "account_number": "6110",
    "vat_code": None,
    "vat_rate": 0.25,
    "vat_amount": 100,
    "reverse_charge_rate": None,
    "created_at": "2026-01-01T00:00:00Z",
    **over,
  }


def customer_doc(invoice: dict[str, Any] | None = None, **over: Any) -> dict[str, Any]:
  """Customer invoice F: 1 000 + 250 moms = 1 250, open on 2026-12-31."""
  row = {
    **make_invoice(
      id="inv-1",
      invoice_number="F-1",
      invoice_date="2026-11-15",
      status="sent",
      subtotal=1000,
      vat_amount=250,
      total=1250,
      remaining_amount=1250,
    ),
    "items": [customer_item()],
    **(invoice or {}),
  }
  return {
    "side": "customer",
    "invoice": row,
    "reference": "F-1",
    "creditNote": False,
    "outstandingOwn": row["total"],
    "customerShareOwn": row["total"],
    **over,
  }


def supplier_doc(invoice: dict[str, Any] | None = None, **over: Any) -> dict[str, Any]:
  """Supplier invoice L: 400 + 100 = 500, open on 2026-12-31."""
  row = make_supplier_invoice(
    **{
      "id": "si-1",
      "supplier_invoice_number": "L-1",
      "arrival_number": 7,
      "invoice_date": "2026-11-20",
      "subtotal": 400,
      "vat_amount": 100,
      "total": 500,
      "remaining_amount": 500,
      **(invoice or {}),
    }
  )
  return {
    "side": "supplier",
    "invoice": row,
    "items": [supplier_item()],
    "supplierType": "swedish_business",
    "reference": "L-1",
    "creditNote": False,
    "outstandingOwn": row["total"],
    "totalOwn": row["total"],
    **over,
  }


NUMERIC = ("debit_amount", "credit_amount", "amount_in_currency", "exchange_rate")


def plain(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """The lines as the TS's toEqual reads them: numbers as numbers, an undefined property as an absent one."""
  return [{k: float(v) if k in NUMERIC else v for k, v in line.items() if v is not None} for line in lines]


def line_on(lines: list[dict[str, Any]], account: str) -> float:
  net = 0.0
  for line in lines:
    if line["account_number"] == account:
      net = round_ore_double(net + float(line["debit_amount"]) - float(line["credit_amount"]))
  return net


@per_invoice_at_pin
class TestBuildKontantmetodCarryLines:
  """Årsomföring per invoice."""

  def test_carries_an_unpaid_invoice_as_its_own_registration_verifikat_without_29xx(self) -> None:
    # A periodiserad line: faktureringsmetoden would credit 29xx and let a schedule dissolve it. Under kontantmetoden
    # no schedule exists.
    items = [
      customer_item(),
      customer_item(
        id="item-2", sort_order=1, line_total=400, unit_price=400, vat_amount=100, accrual_period_start="2026-12-01", accrual_period_end="2027-05-31"
      ),
    ]
    doc = customer_doc({"items": items, "subtotal": 1400, "vat_amount": 350, "total": 1750})
    built = cutoff.build_kontantmetod_carry_lines(doc, "aktiebolag")
    assert built["mode"] == "full"
    assert plain(built["lines"]) == plain(build_invoice_registration_lines(doc["invoice"], "aktiebolag", None, {"deferAccruals": False}))
    assert not any(l["account_number"].startswith("29") for l in built["lines"])
    assert line_on(built["lines"], "1510") == 1750
    assert line_on(built["lines"], "2611") == -350
    assert built["anchorSek"] == 1750

  def test_keeps_the_currency_metadata_on_1510_for_a_foreign_invoice(self) -> None:
    # EUR 100 + 25 at 11.00: moms locked at the invoice rate.
    doc = customer_doc(
      {
        "currency": "EUR",
        "exchange_rate": 11,
        "subtotal": 100,
        "vat_amount": 25,
        "total": 125,
        "items": [customer_item(unit_price=100, line_total=100, vat_amount=25)],
      }
    )
    lines = cutoff.build_kontantmetod_carry_lines(doc, "aktiebolag")["lines"]
    receivable_line = find(plain(lines), "1510")
    assert receivable_line is not None
    assert {k: receivable_line[k] for k in ("debit_amount", "currency", "amount_in_currency", "exchange_rate")} == {
      "debit_amount": 1375,
      "currency": "EUR",
      "amount_in_currency": 125,
      "exchange_rate": 11,
    }
    assert line_on(lines, "2611") == -275

  def test_books_the_full_rot_rut_shape_customer_share_on_1510_skatteverket_on_1513(self) -> None:
    items = [customer_item(unit_price=10000, line_total=10000, vat_amount=2500, deduction_type="rot")]
    doc = customer_doc({"items": items, "subtotal": 10000, "vat_amount": 2500, "total": 12500})
    registration = build_invoice_registration_lines(doc["invoice"], "aktiebolag", None, {"deferAccruals": False})
    deduction = line_on(registration, "1513")
    assert deduction > 0
    share = round_ore_double(12500 - deduction)
    built = cutoff.build_kontantmetod_carry_lines({**doc, "outstandingOwn": share, "customerShareOwn": share}, "aktiebolag")
    assert built["mode"] == "full"
    assert plain(built["lines"]) == plain(registration)
    assert line_on(built["lines"], "1510") == share
    # Full revenue and moms in the closed year.
    assert line_on(built["lines"], "2611") == -2500

  def test_carries_an_open_customer_credit_note_as_its_credit_note_verifikat(self) -> None:
    doc = customer_doc(
      {
        "id": "cn-1",
        "invoice_number": "K-1",
        "credited_invoice_id": "inv-0",
        "subtotal": -500,
        "vat_amount": -125,
        "total": -625,
        "items": [customer_item(unit_price=-500, quantity=1, line_total=-500, vat_amount=-125)],
      },
      creditNote=True,
    )
    built = cutoff.build_kontantmetod_carry_lines(doc, "aktiebolag")
    assert built["mode"] == "full"
    assert plain(built["lines"]) == plain(build_credit_note_lines(doc["invoice"], "aktiebolag", None, {"deferAccruals": False}))
    assert line_on(built["lines"], "1510") == -625

  def test_carries_a_supplier_invoice_as_its_registration_lines_minus_17xx(self) -> None:
    items = [
      supplier_item(),
      supplier_item(
        id="si-item-2",
        account_number="5420",
        line_total=1200,
        vat_amount=300,
        accrual_period_start="2026-12-01",
        accrual_period_end="2027-11-30",
        accrual_balance_account="1790",
      ),
    ]
    doc = supplier_doc({"subtotal": 1600, "vat_amount": 400, "total": 2000}, items=items)
    built = cutoff.build_kontantmetod_carry_lines(doc, "aktiebolag")
    registration = plain(supplier_invoice_registration_lines(doc["invoice"], items, "swedish_business", "Leverantörsfaktura L-1 (ankomstnr 7)", None))
    assert any(l["account_number"] == "1790" for l in registration)
    assert built["mode"] == "full"
    # The registration lines with the periodiserad line on its own cost account: nothing else moves.
    assert plain(built["lines"]) == [{**l, "account_number": "5420"} if l["account_number"] == "1790" else l for l in registration]
    assert line_on(built["lines"], "2440") == -2000
    assert line_on(built["lines"], "2641") == 400

  def test_carries_a_reverse_charge_supplier_invoice_with_its_2614_2645_pair_and_basis_lines(self) -> None:
    doc = supplier_doc(
      {"subtotal": 1000, "vat_amount": 0, "total": 1000, "reverse_charge": True, "vat_treatment": "reverse_charge"},
      items=[supplier_item(account_number="6540", line_total=1000, vat_rate=0, vat_amount=0, reverse_charge_rate=0.25)],
      supplierType="eu_business",
      chart={},
    )
    lines = cutoff.build_kontantmetod_carry_lines(doc, "aktiebolag")["lines"]
    assert line_on(lines, "2440") == -1000
    assert line_on(lines, "2614") == -250
    assert line_on(lines, "2645") == 250
    # Ruta 21/22 basis (EU services: 4535 + 4598 motkonto) nets to zero.
    assert any(l["account_number"] == "4598" for l in lines)

  def test_scales_a_partly_settled_invoice_onto_the_ordinary_moms_accounts(self) -> None:
    # Edge case 7: 500 incl. 100 moms paid in the closed year, 750 open.
    built = cutoff.build_kontantmetod_carry_lines(customer_doc(outstandingOwn=750), "aktiebolag")
    assert built["mode"] == "proportional"
    assert line_on(built["lines"], "1510") == 750
    assert line_on(built["lines"], "3001") == -600
    assert line_on(built["lines"], "2611") == -150
    accounts = [l["account_number"] for l in built["lines"]]
    assert not any(a.startswith("261") and a != "2611" for a in accounts)
    assert not {"2618", "2628", "2638", "2648"} & set(accounts)

  def test_books_an_fx_partial_on_1510_at_exactly_what_the_year_2_clearing_credits_to_the_ore(self) -> None:
    # EUR 333.33 open of 1 000.01 at 11.3713: the clearing path converts the outstanding with header_to_sek_or_throw.
    doc = customer_doc(
      {
        "currency": "EUR",
        "exchange_rate": 11.3713,
        "subtotal": 800.01,
        "vat_amount": 200,
        "total": 1000.01,
        "total_sek": 11371.41,
        "items": [customer_item(unit_price=800.01, line_total=800.01, vat_amount=200)],
      },
      outstandingOwn=333.33,
    )
    built = cutoff.build_kontantmetod_carry_lines(doc, "aktiebolag")
    clearing_sek = float(header_to_sek_or_throw(333.33, None, "EUR", 11.3713))
    assert line_on(built["lines"], "1510") == clearing_sek
    assert float(built["anchorSek"]) == clearing_sek
    assert find(plain(built["lines"]), "1510")["amount_in_currency"] == 333.33  # type: ignore[index]
    assert sum(round(float(l["debit_amount"]) * 100) for l in built["lines"]) == sum(round(float(l["credit_amount"]) * 100) for l in built["lines"])

  def test_scales_a_partly_paid_supplier_invoice_and_keeps_it_balanced(self) -> None:
    built = cutoff.build_kontantmetod_carry_lines(supplier_doc(outstandingOwn=200), "aktiebolag")
    assert built["mode"] == "proportional"
    assert line_on(built["lines"], "2440") == -200
    assert line_on(built["lines"], "6110") == 160
    assert line_on(built["lines"], "2641") == 40

  def test_names_the_invoice_when_the_carry_cannot_be_built(self) -> None:
    doc = customer_doc(
      {
        "currency": "EUR",
        "exchange_rate": None,
        "subtotal": 100,
        "vat_amount": 25,
        "total": 125,
        "items": [customer_item(unit_price=100, line_total=100, vat_amount=25)],
      }
    )
    with pytest.raises(Exception, match="faktura F-1 kunde inte byggas"):
      cutoff.build_kontantmetod_carry_plan(doc, "aktiebolag")

  def test_plans_a_year_end_text_that_can_never_collide_with_the_legacy_race_guard(self) -> None:
    plan = cutoff.build_kontantmetod_carry_plan(customer_doc(), "aktiebolag")
    assert (plan.side, plan.invoice_id, plan.mode, plan.total) == ("customer", "inv-1", "full", 1250)
    assert plan.description == "Kundfaktura F-1: obetald vid bokslut (kontantmetoden)"
    assert plan.notes == "Årsomföring kontantmetoden, BFL 5 kap 2 §, faktura F-1"
    for side in ("customer", "supplier"):
      for credit_note in (False, True):
        assert cutoff.kontantmetod_carry_description(side, "X-1", credit_note) not in KONTANTMETOD_CUTOFF_DESCRIPTIONS.values()


def dr(account: str, amount: float, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": amount, "credit_amount": 0, **extra}


def cr(account: str, amount: float, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": 0, "credit_amount": amount, **extra}


@per_invoice_at_pin
class TestIsCarryClearingVerifikat:
  def test_takes_a_clearing_with_the_settlement_accounts_the_payment_may_touch(self) -> None:
    clears = cutoff.is_carry_clearing_verifikat
    assert clears("customer", False, [dr("1930", 1250), cr("1510", 1250)]) is True
    assert clears("customer", False, [dr("1930", 1249.6), dr("3740", 0.4), cr("1510", 1250)]) is True
    assert clears("customer", False, [dr("1930", 1300), cr("1510", 1250), cr("3960", 50)]) is True
    assert clears("customer", False, [dr("1930", 3750), cr("1513", 3750)]) is True
    assert clears("supplier", False, [dr("2440", 500), dr("6570", 5), {**cr("1930", 0), "credit_amount": "505"}]) is True

  def test_refuses_revenue_cost_moms_and_a_movement_the_wrong_way(self) -> None:
    clears = cutoff.is_carry_clearing_verifikat
    assert clears("customer", False, [dr("1930", 1250), cr("3001", 1000), cr("2611", 250)]) is False
    assert clears("customer", False, [dr("1930", 1250), cr("1510", 1000), cr("2611", 250)]) is False
    assert clears("customer", False, [dr("1510", 1250), cr("1930", 1250)]) is False
    assert clears("supplier", False, [cr("2440", 500), dr("1930", 500)]) is False
    assert clears("customer", False, []) is False

  def test_mirrors_both_for_a_credit_note(self) -> None:
    clears = cutoff.is_carry_clearing_verifikat
    assert clears("customer", True, [dr("1510", 250), cr("1930", 250)]) is True
    assert clears("customer", True, [dr("1930", 250), cr("1510", 250)]) is False
    assert clears("supplier", True, [dr("1930", 100), cr("2440", 100)]) is True


@per_invoice_at_pin
class TestCarryBusinessEventFacts:
  """The business event of one carry."""

  def facts(self, side: str, lines: list[dict[str, Any]], amount: float, mode: str = "full") -> dict[str, Any]:
    return cutoff.carry_business_event_facts(SimpleNamespace(side=side, mode=mode, total=amount, lines=lines))

  def test_states_the_1510_leg_and_the_utgaende_moms_per_treatment_of_a_customer_carry(self) -> None:
    lines = [dr("1510", 1370), cr("3001", 1000), cr("3002", 100), cr("2611", 250), cr("2621", 12), cr("2621", 8)]
    assert self.facts("customer", lines, 1370) == {
      "amount": 1370,
      "tax_amounts": [
        {"tax": "vat", "treatment": "standard_25", "amount_sek": 250},
        {"tax": "vat", "treatment": "reduced_12", "amount_sek": 20},
      ],
      "manual_lines": False,
    }

  def test_states_a_credit_notes_carrys_moms_as_a_magnitude(self) -> None:
    facts = self.facts("customer", [cr("1510", 625), dr("3001", 500), dr("2611", 125)], 625)
    assert facts["tax_amounts"] == [{"tax": "vat", "treatment": "standard_25", "amount_sek": 125}]

  def test_states_a_supplier_carrys_ingaende_moms_with_no_treatment_and_no_reverse_charge_pair(self) -> None:
    ordinary = self.facts("supplier", [dr("6110", 400), dr("2641", 100), cr("2440", 500)], 500)
    assert ordinary["tax_amounts"] == [{"tax": "vat", "treatment": None, "amount_sek": 100}]
    reverse_charge = self.facts("supplier", [dr("4535", 1000), cr("2614", 250), dr("2645", 250), cr("2440", 1000)], 1000)
    assert reverse_charge["tax_amounts"] == []

  def test_states_no_moms_on_an_export_carry_and_marks_a_manual_carrys_lines_as_the_accountants(self) -> None:
    assert self.facts("customer", [dr("1510", 800), cr("3105", 800)], 800)["tax_amounts"] == []
    assert self.facts("customer", [dr("1510", 1250), cr("3001", 1000), cr("2611", 250)], 1250, "manual")["manual_lines"] is True


# ── Paid after period end, before the cut-off posted (edge case 1): E is the kontantmetod cash verifikat, C the carry ──


def shape(lines: list[dict[str, Any]]) -> list[tuple[str, float, float]]:
  return sorted((l["account_number"], float(l["debit_amount"]), float(l["credit_amount"])) for l in lines)


# Customer invoice F: 1 000 + 250 moms. C as the registration builder books it. Supplier invoice L: 400 + 100.
C_CUSTOMER = [dr("1510", 1250), cr("3001", 1000), cr("2611", 250)]
E_CUSTOMER = [dr("1930", 1250), cr("3001", 1000), cr("2611", 250)]
C_SUPPLIER = [dr("6110", 400), dr("2641", 100), cr("2440", 500)]
E_SUPPLIER = [dr("6110", 400), dr("2641", 100), cr("1930", 500)]


@per_invoice_at_pin
class TestBuildPaidBeforePostingCorrectionLines:
  def build(self, **over: Any) -> list[dict[str, Any]]:
    args = {"side": "customer", "reference": "F-1", "cashLines": E_CUSTOMER, "carryLines": C_CUSTOMER, "paymentAmount": 1250, **over}
    return cutoff.build_paid_before_posting_correction_lines(args)

  def eur_carry(self) -> list[dict[str, Any]]:
    """EUR 100 + 25 carried at 11.00."""
    return [dr("1510", 1375, currency="EUR", amount_in_currency=125), cr("3001", 1100), cr("2611", 275)]

  def test_replaces_revenue_and_moms_with_a_1510_clearing(self) -> None:
    lines = self.build()
    assert shape(lines) == [("1510", 0, 1250), ("1930", 1250, 0)]
    assert total(lines) == {"debit": 1250, "credit": 1250}

  def test_replaces_cost_and_moms_with_a_2440_clearing_keeping_the_bank_fee(self) -> None:
    cash = [cr("1930", 525) if l["account_number"] == "1930" else l for l in E_SUPPLIER]
    lines = self.build(side="supplier", reference="L-1", paymentAmount=500, carryLines=C_SUPPLIER, cashLines=[*cash, dr("6570", 25)])
    assert shape(lines) == [("1930", 0, 525), ("2440", 500, 0), ("6570", 25, 0)]

  def test_books_the_fx_difference_on_3960_or_7960_against_the_carried_sek(self) -> None:
    # Paid at 11.20 (1 400 kr), then at 10.80.
    gain = self.build(carryLines=self.eur_carry(), paymentAmount=125, cashLines=[dr("1930", 1400), cr("3001", 1120), cr("2611", 280)])
    assert shape(gain) == [("1510", 0, 1375), ("1930", 1400, 0), ("3960", 0, 25)]
    loss = self.build(carryLines=self.eur_carry(), paymentAmount=125, cashLines=[dr("1930", 1350), cr("3001", 1080), cr("2611", 270)])
    assert shape(loss) == [("1510", 0, 1375), ("1930", 1350, 0), ("7960", 25, 0)]

  def test_drops_the_1513_leg_of_a_rot_payment_the_carry_holds_it(self) -> None:
    carry = [dr("1510", 8750), dr("1513", 3750), cr("3001", 10000), cr("2611", 2500)]
    cash = [dr("1930", 8750), dr("1513", 3750), cr("3001", 10000), cr("2611", 2500)]
    assert shape(self.build(carryLines=carry, cashLines=cash, paymentAmount=8750)) == [("1510", 0, 8750), ("1930", 8750, 0)]

  def test_clears_a_part_of_a_foreign_carry_at_the_carry_rate(self) -> None:
    lines = self.build(carryLines=self.eur_carry(), paymentAmount=50, cashLines=[dr("1930", 560), cr("3001", 448), cr("2611", 112)])
    assert shape(lines) == [("1510", 0, 550), ("1930", 560, 0), ("3960", 0, 10)]

  def test_clears_only_the_part_a_sek_payment_row_covers(self) -> None:
    lines = self.build(cashLines=[dr("1930", 500), cr("3001", 400), cr("2611", 100)], paymentAmount=500)
    assert shape(lines) == [("1510", 0, 500), ("1930", 500, 0)]

  def test_reverses_the_sides_for_a_credit_note_carry(self) -> None:
    carry = [cr("1510", 1250), dr("3001", 1000), dr("2611", 250)]
    cash = [cr("1930", 1250), dr("3001", 1000), dr("2611", 250)]
    assert shape(self.build(carryLines=carry, cashLines=cash)) == [("1510", 1250, 0), ("1930", 0, 1250)]

  def test_refuses_what_the_rule_does_not_cover_naming_why(self) -> None:
    refused = cutoff.KontantmetodCorrectionError
    # A SEK bank leg that does not match the carried amount it clears.
    with pytest.raises(refused, match="stämmer inte"):
      self.build(cashLines=[dr("1930", 1200), cr("3001", 960), cr("2611", 240)], paymentAmount=1250)
    # A revenue account the carry does not book.
    with pytest.raises(refused, match="3002"):
      self.build(cashLines=[dr("1930", 1250), cr("3002", 1000), cr("2611", 250)])
    # More paid than was carried.
    with pytest.raises(refused, match="större än"):
      self.build(paymentAmount=1300)
    # A carry without exactly one 1510 line.
    with pytest.raises(refused, match="1510"):
      self.build(carryLines=[cr("3001", 1000), cr("2611", 250), dr("1930", 1250)])


# ── Manual carries (KONTANTMETOD_CUTOFF_ROT_PARTIAL_MANUAL): a ROT/RUT invoice part paid in the closed year ─────────

MISMATCH = "KONTANTMETOD_MANUAL_CARRY_DEDUCTION_MISMATCH"
MANUAL_LINES = [dr("1510", 4750), dr("1513", 2035.71), cr("3001", 5428.57), cr("2611", 1357.14)]
AR, SKV, REVENUE, MOMS = MANUAL_LINES


def manual_target(**over: Any) -> Any:
  return cutoff.RotPartialManualInvoice(
    **{
      "invoice_id": "inv-1",
      "reference": "F-1",
      "credit_note": False,
      "open_customer_share_sek": 4750,
      "open_deduction_sek": 2035.71,
      "open_part_has_vat": True,
      **over,
    }
  )


@per_invoice_at_pin
class TestManualCarries:
  def test_turns_valid_lines_into_a_manual_plan_that_posts_and_links_like_a_carry(self) -> None:
    plan = cutoff.build_kontantmetod_manual_carry_plan(manual_target(), MANUAL_LINES)
    assert (plan.side, plan.invoice_id, plan.reference, plan.credit_note, plan.mode, plan.total) == ("customer", "inv-1", "F-1", False, "manual", 4750)
    assert plan.description == "Kundfaktura F-1: obetald vid bokslut (kontantmetoden)"
    assert "Manuell årsomföring" in plan.notes
    assert [l["account_number"] for l in plan.lines] == ["1510", "1513", "3001", "2611"]

  @pytest.mark.parametrize(
    ("lines", "message"),
    [
      pytest.param([AR, REVENUE, MOMS], "balanserar inte", id="an unbalanced verifikat"),
      pytest.param([dr("1510", 4000), cr("3001", 3200), cr("2611", 800)], "kundfordran", id="the wrong customer share on 151x"),
      pytest.param([AR, SKV, REVENUE, cr("2999", 1357.14)], "konto 2999 hör inte till en årsomföring", id="an account outside revenue and output moms"),
      pytest.param([AR, SKV, cr("3001", 6785.71)], "momsen för den obetalda delen saknas", id="no moms on an open part that carries moms"),
      pytest.param([AR, SKV, cr("2611", 6785.71)], "intäkten för den obetalda delen saknas", id="no revenue"),
      pytest.param([dr("1510", 4750), cr("1930", 4750)], "19xx", id="money on 19xx"),
      pytest.param([{**AR, "account_number": 1510}, SKV, REVENUE, MOMS], "kontonummer", id="an account given as a number"),
      pytest.param([{**AR, "credit_amount": 1}, SKV, REVENUE, MOMS], "antingen debet eller kredit", id="a line with both sides"),
      pytest.param([{**AR, "debit_amount": 4750.001}, SKV, REVENUE, MOMS], "under öre", id="sub-öre amounts"),
    ],
  )
  def test_refuses(self, lines: list[dict[str, Any]], message: str) -> None:
    with pytest.raises(cutoff.KontantmetodManualCarryError, match=message):
      cutoff.build_kontantmetod_manual_carry_plan(manual_target(), lines)

  def test_takes_a_credit_note_on_the_opposite_side(self) -> None:
    plan = cutoff.build_kontantmetod_manual_carry_plan(
      manual_target(credit_note=True, open_deduction_sek=0), [dr("3001", 3800), dr("2611", 950), cr("1510", 4750)]
    )
    assert plan.credit_note is True
    assert plan.description == "Kreditfaktura F-1: oreglerad vid bokslut (kontantmetoden)"

  def test_accepts_only_invoices_waiting_for_a_manual_carry_each_once(self) -> None:
    collection = SimpleNamespace(rot_partial_manual_invoices=[manual_target()])
    resolve, refused = cutoff.resolve_kontantmetod_manual_carries, cutoff.KontantmetodManualCarryError
    named = {"invoice_id": "inv-1", "lines": MANUAL_LINES}
    assert resolve(collection, None) == []
    assert len(resolve(collection, [named])) == 1
    with pytest.raises(refused, match="väntar inte på en manuell årsomföring"):
      resolve(collection, [{**named, "invoice_id": "inv-2"}])
    with pytest.raises(refused, match="två gånger"):
      resolve(collection, [named, named])
    with pytest.raises(refused):
      resolve(collection, {"invoice_id": "inv-1"})


@per_invoice_at_pin
class TestManualCarry1513IsExactlySkatteverketsShareOfTheOpenPart:
  """Review of #3440: less than Skatteverket's open share left the year-2 payout clearing 1513 with no moms behind it."""

  def with_deduction(self, deduction: float) -> list[dict[str, Any]]:
    return [AR, dr("1513", deduction), cr("3001", round_ore_double(4750 + deduction - 1357.14)), MOMS]

  def refusal(self, lines: list[dict[str, Any]]) -> Any:
    with pytest.raises(cutoff.KontantmetodManualCarryError) as raised:
      cutoff.build_kontantmetod_manual_carry_plan(manual_target(), lines)
    return raised.value

  def test_refuses_less_than_the_share(self) -> None:
    err = self.refusal(self.with_deduction(1000))
    assert err.code == MISMATCH
    assert "1513 ska vara exakt Skatteverkets andel av den obetalda delen, 2035.71 kr" in str(err)
    assert "bokför 1000 kr" in str(err)

  def test_refuses_one_ore_less_than_the_share(self) -> None:
    assert self.refusal(self.with_deduction(2035.70)).code == MISMATCH

  def test_refuses_nothing_on_1513(self) -> None:
    assert self.refusal([AR, cr("3001", 3392.86), MOMS]).code == MISMATCH

  def test_refuses_more_than_the_share(self) -> None:
    err = self.refusal(self.with_deduction(3750))
    assert err.code == MISMATCH
    assert "bokför 3750 kr" in str(err)

  def test_refuses_1513_on_the_wrong_side(self) -> None:
    assert self.refusal([AR, cr("1513", 2035.71), cr("3001", 1357.15), MOMS]).code == MISMATCH

  def test_accepts_exactly_the_share_with_the_full_revenue_and_moms_of_the_open_part(self) -> None:
    plan = cutoff.build_kontantmetod_manual_carry_plan(manual_target(), self.with_deduction(2035.71))
    assert line_on(plan.lines, "1513") == 2035.71
    # The 1513 share is backed by revenue and moms, not by another receivable.
    booked = round_ore_double(-line_on(plan.lines, "3001") - line_on(plan.lines, "2611"))
    assert booked == round_ore_double(line_on(plan.lines, "1510") + line_on(plan.lines, "1513"))

  def test_takes_no_1513_and_no_moms_when_the_open_part_has_neither(self) -> None:
    target = manual_target(open_deduction_sek=0, open_part_has_vat=False)
    assert len(cutoff.build_kontantmetod_manual_carry_plan(target, [AR, cr("3001", 4750)]).lines) == 2
    with pytest.raises(cutoff.KontantmetodManualCarryError, match="ingen moms"):
      cutoff.build_kontantmetod_manual_carry_plan(target, [AR, cr("3001", 3800), cr("2611", 950)])
