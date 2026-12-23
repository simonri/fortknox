"""Port of src/lib/bookkeeping/__tests__/voucher-line-vat-code.test.ts (46 cases): the server's half, what a momskod may
be on an account and the lines a code generates on a voucher line.

The other half is the manual verifikat form's: the groups of lines as the form edits them, an account's own code
switching itself on, vatCodeAfterAccountChange and foldGeneratedVatLines run against the web copy in
apps/web/src/lib/bookkeeping/voucher-line-vat-code.test.ts. The rutor a verifikat fills (rutorFromTotals,
rcBasisTotalsByRate) and resolveEffectiveVatRate are reports': those assertions are sibling cases waiting for them. The
form's cases that assert rutor have that half here too, on the lines the form posts.
"""

from collections.abc import Sequence
from typing import Any

import pytest
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.proposal_lines import proposal_lines_to_form_lines
from api.bookkeeping.proposal_preview import to_proposal_lines
from api.bookkeeping.rc_basis_reconcile import reconcile_rc_basis_with_cost_lines
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.bookkeeping.vat_entries import chart_vat_treatments_of, cost_account_rc_basis_rate
from api.bookkeeping.voucher_line_vat_code import (
  VoucherLineVatCode,
  VoucherLineVatCodeRule,
  reverse_charge_account_conflict,
  vat_code_basis_box,
  vat_code_lines_for_line,
  vat_code_rule_for_account,
)
from api.reports.service import rutor_from_totals
from api.reports.vat_filing_gate import rc_basis_totals_by_rate
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs, fake_vat_treatment_stubs
from api.tests.fixtures.accounted_rows import make_transaction
from api.vat import service as vat

RUTOR = "api.reports.service.rutor_from_totals"
NON_EU_25: VoucherLineVatCode = {"kind": "non_eu_services", "rate": 0.25}
FREE: VoucherLineVatCodeRule = {"mode": "free"}


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_currency_owner_stubs(monkeypatch)
  fake_vat_treatment_stubs(monkeypatch)


def line(account: str, debit: Any = 0, credit: Any = 0) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit}


def treatment(name: str, rate: float | str | None = None) -> dict[str, Any]:
  return {"default_vat_treatment": name, "default_vat_rate": rate}


def triples(lines: Sequence[dict[str, Any]]) -> list[tuple[str, float, float]]:
  return [(ln["account_number"], ln["debit_amount"], ln["credit_amount"]) for ln in lines]


def totals_of(lines: Sequence[dict[str, Any]]) -> dict[str, dict[str, float]]:
  totals: dict[str, dict[str, float]] = {}
  for ln in lines:
    total = totals.setdefault(ln["account_number"], {"debit": 0, "credit": 0})
    total["debit"] += float(ln["debit_amount"] or 0)
    total["credit"] += float(ln["credit_amount"] or 0)
  return totals


def dynamic_for(account: str, row: dict[str, Any] | None) -> dict[str, Any]:
  """The declaration's own view of a chart row (fetch_dynamic_vat_accounts, reduced to one account)."""
  configured = (row or {}).get("default_vat_treatment")
  if not vat.is_account_vat_treatment(configured):
    return {"mappingByAccount": {}, "explicitAccounts": set()}
  mapping = vat.resolve_vat_treatment_ruta(configured, int(account[0]), account)
  return {"mappingByAccount": {account: mapping} if mapping else {}, "explicitAccounts": {account}}


class TestVatCodeLinesForLineOnAnOrdinaryCostAccount:
  def test_books_the_purchase_exactly_as_the_categorisation_flow_books_it(self) -> None:
    """crm#1096: 6540 with the momskod "tjänster från land utanför EU, 25 %"."""
    generated = vat_code_lines_for_line(line("6540", 1000), FREE, NON_EU_25)
    assert triples(generated) == [("2645", 250, 0), ("2614", 0, 250), ("4531", 1000, 0), ("4598", 0, 1000)]
    categorised = build_mapping_result_from_category(
      "expense_software", make_transaction(amount=-1000), True, "aktiebolag", "reverse_charge", None, None, "non_eu_services"
    )
    assert [(*t, ln["line_description"]) for t, ln in zip(triples(generated), generated, strict=True)] == [
      (ln["account_number"], ln["debit_amount"], ln["credit_amount"], ln["description"]) for ln in categorised["vat_lines"]
    ]

  @pytest.mark.needs_stub(RUTOR)
  def test_lands_in_rutor_22_30_and_48_and_leaves_ruta_49_at_zero(self) -> None:
    booked = [line("6540", 1000), *vat_code_lines_for_line(line("6540", 1000), FREE, NON_EU_25), line("1930", 0, 1000)]
    rutor = rutor_from_totals(totals_of(booked))
    assert [rutor[f"ruta{n}"] for n in ("22", "30", "48", "49", "21", "10")] == [1000, 250, 250, 0, 0, 0]

  KINDS = [("eu_goods", "4515", "ruta20"), ("eu_services", "4535", "ruta21"), ("non_eu_services", "4531", "ruta22"), ("domestic_services", "4425", "ruta24")]

  @pytest.mark.parametrize(("kind", "basis_account", "ruta"), KINDS)
  def test_a_kinds_code_books_its_basis_on_its_account(self, kind: Any, basis_account: str, ruta: str) -> None:
    code: VoucherLineVatCode = {"kind": kind, "rate": 0.25}
    generated = {ln["account_number"]: ln for ln in vat_code_lines_for_line(line("6540", 800), FREE, code)}
    assert generated[basis_account]["debit_amount"] == 800
    assert generated["4598"]["credit_amount"] == 800
    assert vat_code_basis_box(FREE, code) == ruta

  @pytest.mark.needs_stub(RUTOR)
  @pytest.mark.parametrize(("kind", "basis_account", "ruta"), KINDS)
  def test_a_kinds_basis_fills_its_ruta(self, kind: Any, basis_account: str, ruta: str) -> None:
    assert rutor_from_totals(totals_of(vat_code_lines_for_line(line("6540", 800), FREE, {"kind": kind, "rate": 0.25})))[ruta] == 800

  def test_takes_the_2647_input_leg_for_domestic_reverse_charge_and_2645_for_the_rest(self) -> None:
    domestic = vat_code_lines_for_line(line("6540", 1000), FREE, {"kind": "domestic_services", "rate": 0.25})
    assert [ln["account_number"] for ln in domestic] == ["2647", "2614", "4425", "4598"]
    eu_goods = vat_code_lines_for_line(line("4010", 1000), FREE, {"kind": "eu_goods", "rate": 0.25})
    assert [ln["account_number"] for ln in eu_goods] == ["2645", "2614", "4515", "4598"]

  @pytest.mark.parametrize(("rate", "output", "basis", "vat"), [(0.12, "2624", "4532", 120), (0.06, "2634", "4533", 60)])
  def test_self_assesses_a_rate_on_its_own_output_account_and_basis_account(self, rate: float, output: str, basis: str, vat: int) -> None:
    generated = vat_code_lines_for_line(line("6540", 1000), FREE, {"kind": "non_eu_services", "rate": rate})
    assert triples(generated) == [("2645", vat, 0), (output, 0, vat), (basis, 1000, 0), ("4598", 0, 1000)]

  def test_mirrors_every_line_for_a_credit_note_booked_on_the_credit_side(self) -> None:
    generated = vat_code_lines_for_line(line("6540", 0, 400), FREE, NON_EU_25)
    assert triples(generated) == [("2645", 0, 100), ("2614", 100, 0), ("4531", 0, 400), ("4598", 400, 0)]

  @pytest.mark.needs_stub(RUTOR)
  def test_a_credit_note_lowers_its_ruta(self) -> None:
    assert rutor_from_totals(totals_of(vat_code_lines_for_line(line("6540", 0, 400), FREE, NON_EU_25)))["ruta22"] == -400

  def test_rounds_the_self_assessed_vat_to_ore(self) -> None:
    generated = vat_code_lines_for_line(line("6540", 333.33), FREE, NON_EU_25)
    assert triples(generated)[:3] == [("2645", 83.33, 0), ("2614", 0, 83.33), ("4531", 333.33, 0)]

  def test_generates_nothing_without_a_positive_amount_or_on_an_account_that_takes_no_momskod(self) -> None:
    for amount in ("", "0", "abc", "-50", None):
      assert vat_code_lines_for_line(line("6540", amount), FREE, NON_EU_25) == []
    assert vat_code_lines_for_line(line("3001", 1000), {"mode": "none"}, NON_EU_25) == []


class TestVatCodeRuleForAccount:
  def test_lets_an_ordinary_cost_account_take_any_momskod(self) -> None:
    for account in ("4010", "5410", "6540", "6991"):
      assert vat_code_rule_for_account(account, None) == FREE
    assert vat_code_rule_for_account("6540", treatment("standard_25", 0.25)) == FREE

  @pytest.mark.parametrize(
    ("account", "kind", "rate", "box"),
    [
      ("4531", "non_eu_services", 0.25, "ruta22"),
      ("4536", "eu_services", 0.12, "ruta21"),
      ("4517", "eu_goods", 0.06, "ruta20"),
      ("4425", "domestic_services", 0.25, "ruta24"),
      ("4416", "domestic_services", 0.12, "ruta23"),
    ],
  )
  def test_fixes_an_unconfigured_bas_basis_account(self, account: str, kind: str, rate: float, box: str) -> None:
    assert vat_code_rule_for_account(account, None) == {"mode": "fixed", "code": {"kind": kind, "rate": rate}, "box": box}

  @pytest.mark.parametrize(
    ("momskod", "kind", "box"),
    [
      ("reverse_charge_eu_goods", "eu_goods", "ruta20"),
      ("reverse_charge_eu_services", "eu_services", "ruta21"),
      ("reverse_charge_non_eu_services", "non_eu_services", "ruta22"),
      ("reverse_charge_domestic", "domestic_services", "ruta24"),
    ],
  )
  def test_fixes_an_account_whose_momskod_is_reverse_charge(self, momskod: str, kind: str, box: str) -> None:
    assert vat_code_rule_for_account("6540", treatment(momskod)) == {"mode": "fixed", "code": {"kind": kind, "rate": 0.25}, "box": box}

  def test_reads_a_domestic_reverse_charge_goods_account_as_ruta_23_with_the_2647_input_leg(self) -> None:
    rule = vat_code_rule_for_account("4010", treatment("reverse_charge_domestic"))
    assert rule == {"mode": "fixed", "code": {"kind": "domestic_services", "rate": 0.25}, "box": "ruta23"}
    generated = vat_code_lines_for_line(line("4010", 1000), rule, {"kind": "domestic_services", "rate": 0.25})
    assert triples(generated) == [("2647", 250, 0), ("2614", 0, 250)]

  @pytest.mark.parametrize(("configured", "rate"), [(0.12, 0.12), (None, 0.25), ("0.06", 0.06)])
  def test_takes_the_rate_the_declaration_buckets_the_accounts_basis_at(self, configured: Any, rate: float) -> None:
    """The rates are what resolveEffectiveVatRate (reports) answers in the TS: the configured momssats, else the
    treatment's default."""
    rule = vat_code_rule_for_account("4516", treatment("reverse_charge_eu_goods", configured))
    assert rule["mode"] == "fixed"
    assert rule["code"]["rate"] == rate

  @pytest.mark.parametrize(
    ("account", "row"),
    [
      *((account, None) for account in ("3001", "1930", "2645", "7010", "4598", "4512", "4545", "4547")),
      ("6540", treatment("triangulation_eu_goods")),
      ("4535", treatment("import_goods")),
      ("4535", treatment("reverse_charge_eu_services", 0)),
    ],
  )
  def test_gives_an_account_no_momskod(self, account: str, row: dict[str, Any] | None) -> None:
    assert vat_code_rule_for_account(account, row) == {"mode": "none"}

  FIXED = [
    *((account, None) for account in ("4531", "4416", "4425")),
    ("6540", treatment("reverse_charge_eu_services")),
    ("4010", treatment("reverse_charge_domestic")),
    ("5420", treatment("reverse_charge_non_eu_services", 0.12)),
  ]
  AGREE = [("6540", None), ("4010", None), *FIXED, ("4535", treatment("standard_25"))]

  @pytest.mark.parametrize(("account", "row"), AGREE)
  def test_agrees_with_the_producers_basis_rule(self, account: str, row: dict[str, Any] | None) -> None:
    """The same sats as the producers' rule (crm#1096)."""
    rule = vat_code_rule_for_account(account, row)
    code = chart_vat_treatments_of([{"account_number": account, **row}])[account] if row else None
    assert (rule["code"]["rate"] if rule["mode"] == "fixed" else None) == cost_account_rc_basis_rate(account, code)

  @pytest.mark.needs_stub(RUTOR)
  @pytest.mark.parametrize(("account", "row"), FIXED)
  def test_agrees_with_the_box_the_declaration_fills(self, account: str, row: dict[str, Any] | None) -> None:
    rule = vat_code_rule_for_account(account, row)
    assert rule["mode"] == "fixed"
    assert rutor_from_totals(totals_of([line(account, 1000)]), dynamic_for(account, row))[rule["box"]] == 1000


class TestReverseChargeAccountConflict:
  @pytest.mark.parametrize(
    ("account", "row", "conflict"),
    [
      ("4598", None, {"reason": "basis_offset"}),
      ("4512", None, {"reason": "other_box", "box": "ruta37"}),
      ("4545", None, {"reason": "other_box", "box": "ruta50"}),
      ("4547", None, {"reason": "other_box", "box": "ruta50"}),
      ("6540", treatment("triangulation_eu_goods"), {"reason": "other_box", "box": "ruta37"}),
      ("6540", treatment("import_goods"), {"reason": "other_box", "box": "ruta50"}),
      ("6540", treatment("reverse_charge_eu_services", 0), {"reason": "no_rate"}),
    ],
  )
  def test_refuses_a_purchase_cost_account_that_declares_another_box_itself_whatever_box_is_stated(self, account: str, row: Any, conflict: Any) -> None:
    assert reverse_charge_account_conflict(account, row) == conflict
    assert reverse_charge_account_conflict(account, row, "eu_services") == conflict

  def test_refuses_an_own_box_account_only_for_another_box_than_the_one_stated(self) -> None:
    assert reverse_charge_account_conflict("4531", None, "eu_services") == {"reason": "other_kind", "box": "ruta22", "kind": "non_eu_services"}
    goods = treatment("reverse_charge_eu_goods")
    assert reverse_charge_account_conflict("6540", goods, "eu_services") == {"reason": "other_kind", "box": "ruta20", "kind": "eu_goods"}
    assert reverse_charge_account_conflict("4531", None, "non_eu_services") is None
    assert reverse_charge_account_conflict("4531", None) is None

  def test_compares_the_boxes_so_domestic_goods_ruta_23_refuse_domestic_services_ruta_24(self) -> None:
    refused = {"reason": "other_kind", "box": "ruta23", "kind": "domestic_services"}
    domestic = treatment("reverse_charge_domestic")
    assert reverse_charge_account_conflict("4415", None, "domestic_services") == refused
    assert reverse_charge_account_conflict("4010", domestic, "domestic_services") == refused
    assert reverse_charge_account_conflict("4415", None) is None
    assert reverse_charge_account_conflict("4425", None, "domestic_services") is None
    assert reverse_charge_account_conflict("6540", domestic, "domestic_services") is None

  @pytest.mark.parametrize("account", ["6540", "5420", "7610", "1630", "2893"])
  def test_lets_an_ordinary_cost_account_and_one_outside_class_4_6_take_the_purchase_with_its_pair(self, account: str) -> None:
    assert reverse_charge_account_conflict(account, None, "eu_services") is None


class TestAnAccountWithItsOwnBoxKeepsThePerRateIdentity:
  @pytest.mark.needs_stub(RUTOR)
  def test_books_4531_at_its_own_25_percent(self) -> None:
    """The declaration half of "books 4531 at its own 25 % whatever rate was chosen": the web copy's case holds the
    lines the form posts."""
    rule = vat_code_rule_for_account("4531", None)
    totals = totals_of([line("4531", 1000), *vat_code_lines_for_line(line("4531", 1000), rule, rule["code"]), line("1930", 0, 1000)])
    rutor = rutor_from_totals(totals)
    assert [rutor[f"ruta{n}"] for n in ("22", "21", "30", "31")] == [1000, 0, 250, 0]
    assert rc_basis_totals_by_rate(totals, {}) == {"r25": 1000, "r12": 0, "r6": 0}

  @pytest.mark.needs_stub(RUTOR)
  def test_keeps_the_base_of_an_account_set_to_eu_services_in_ruta_21(self) -> None:
    """The declaration half of "... when another kind was chosen": the form posts the account's own code."""
    row = treatment("reverse_charge_eu_services")
    rule = vat_code_rule_for_account("6540", row)
    booked = [line("6540", 1000), *vat_code_lines_for_line(line("6540", 1000), rule, rule["code"]), line("1930", 0, 1000)]
    rutor = rutor_from_totals(totals_of(booked), dynamic_for("6540", row))
    assert [rutor[f"ruta{n}"] for n in ("21", "22", "30", "48")] == [1000, 0, 250, 250]


class TestAPurchaseIsDeclaredOnce:
  """The declaration half of the form's cases: ruta 22 / 30 / 48 of the verifikat the web copy's cases hold."""

  @staticmethod
  def declared(lines: Sequence[dict[str, Any]]) -> list[Any]:
    rutor = rutor_from_totals(totals_of(lines))
    return [rutor[f"ruta{n}"] for n in ("22", "30", "48")]

  @staticmethod
  def categorised_lines() -> list[dict[str, Any]]:
    tx = make_transaction(amount=-1000)
    mapping = build_mapping_result_from_category("expense_software", tx, True, "aktiebolag", "reverse_charge", None, None, "non_eu_services")
    return build_transaction_entry_lines(tx, mapping)

  @staticmethod
  def bank_proposal(cost_account: str | None) -> list[dict[str, Any]]:
    tx = make_transaction(amount=-1000, amount_sek=-1000, currency="SEK", exchange_rate=1)
    mapping = build_mapping_result_from_category("expense_software", tx, True, "aktiebolag", "reverse_charge", None, None, "non_eu_services")
    if cost_account:
      mapping["debit_account"] = cost_account
    lines = build_transaction_entry_lines(tx, reconcile_rc_basis_with_cost_lines(mapping, chart_vat_treatments_of([])))
    return proposal_lines_to_form_lines(to_proposal_lines(tx, lines), {"settlementAccount": "1930"})

  @pytest.mark.needs_stub(RUTOR)
  @pytest.mark.parametrize("counter", ["1930", "2440", "2018", "2893"])
  def test_switches_on_for_a_purchase_on_4531(self, counter: str) -> None:
    generated = vat_code_lines_for_line(line("4531", 1000), vat_code_rule_for_account("4531", None), NON_EU_25)
    assert self.declared([line("4531", 1000), *generated, line(counter, 0, 1000)]) == [1000, 250, 250]

  @pytest.mark.needs_stub(RUTOR)
  def test_accepts_the_bas_shape_with_a_typed_4531_4598_pair_and_4531s_own_code(self) -> None:
    generated = vat_code_lines_for_line(line("4531", 1000), vat_code_rule_for_account("4531", None), NON_EU_25)
    booked = [line("6540", 1000), line("1930", 0, 1000), line("4531", 1000), *generated, line("4598", 0, 1000)]
    assert self.declared(booked) == [1000, 250, 250]

  def test_the_producers_store_the_lines_the_web_cases_write_out(self) -> None:
    pair = [("2645", 250, 0), ("2614", 0, 250)]
    basis = [("4531", 1000, 0), ("4598", 0, 1000)]
    assert triples(self.categorised_lines()) == [*pair, *basis, ("5420", 1000, 0), ("1930", 0, 1000)]

    def numbers(lines: Sequence[dict[str, Any]]) -> list[tuple[str, float, float]]:
      return [(a, float(d or 0), float(c or 0)) for a, d, c in triples(lines)]

    assert numbers(self.bank_proposal(None)) == [*pair, *basis, ("5420", 1000, 0), ("1930", 0, 1000)]
    assert numbers(self.bank_proposal("4531")) == [*pair, ("4531", 1000, 0), ("1930", 0, 1000)]

  @pytest.mark.needs_stub(RUTOR)
  def test_counts_a_categorised_verifikats_purchase_once(self) -> None:
    assert self.declared(self.categorised_lines()) == [1000, 250, 250]

  @pytest.mark.needs_stub(RUTOR)
  @pytest.mark.parametrize("cost_account", [None, "4531"])
  def test_counts_a_bank_proposals_purchase_once(self, cost_account: str | None) -> None:
    assert self.declared(self.bank_proposal(cost_account)) == [1000, 250, 250]
