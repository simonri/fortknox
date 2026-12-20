"""lib/bookkeeping/__tests__/proposal-lines.test.ts: the client half of the proposal preview, resolving a template's
accounts for the legal form and handing proposal lines to the manual form.

At head the TS file keeps only those two; the lines themselves (computeProposalLines, its engine parity, the underlag
moms override) moved to proposal-preview.test.ts with proposal-preview.ts (bookkeeping.api.15), and staticTemplateToFormLines
to the web port. Their cases stay here against the old-pin port until bookkeeping.delta.21 brings proposal-lines.ts to
head and removes what they test.

ledger's buildCurrencyMetadata (and the dimension helpers the engine comparisons call) are faked with their TS bodies
while they are PortStubs (fake_counterparty_owner_stubs).
"""

from decimal import Decimal
from typing import Any, cast

import pytest
from api.bookkeeping.booking_templates import get_template_by_id
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.counterparty_templates import CounterpartyTemplateMatch, build_mapping_result_from_counterparty_template
from api.bookkeeping.proposal_lines import (
  apply_vat_amount_to_lines,
  compute_proposal_lines,
  proposal_lines_to_form_lines,
  resolve_template_accounts_for_entity,
  static_template_to_form_lines,
)
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.common.js_json import js_number
from api.money import from_double, round_ore_double, to_double
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs
from api.tests.fixtures.accounted_rows import make_categorization_template, make_transaction
from api.tests.port_manifest import behind_pin

PROPOSAL_LINES_HEAD = behind_pin("files", "src/lib/bookkeeping/proposal-lines.ts", "the skattekonto account, the radtext and bank text, the 19xx swap")
resolve_accounts = cast(Any, resolve_template_accounts_for_entity)


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_counterparty_owner_stubs(monkeypatch)


def L(side: str, account: str, amount: float, settlement: bool = False) -> dict[str, Any]:
  line: dict[str, Any] = {"side": side, "account": account, "amount": from_double(float(amount))}
  if settlement:
    line["settlement"] = True
  return line


def sum_side(lines: list[dict[str, Any]], side: str) -> float:
  total = 0.0
  for line in lines:
    if line["side"] == side:
      total += to_double(line["amount"])
  return round_ore_double(total)


def as_set(rows: list[tuple[str, Any, Any]]) -> list[str]:
  """The TS's `rows.map((r) => r.join(':')).sort()` over (account, debit, credit) numbers."""
  return sorted(f"{a}:{js_number(to_double(d))}:{js_number(to_double(c))}" for a, d, c in rows)


def proposal_rows(lines: list[dict[str, Any]]) -> list[tuple[str, Any, Any]]:
  return [(line["account"], line["amount"] if line["side"] == "debet" else 0, line["amount"] if line["side"] == "kredit" else 0) for line in lines]


def engine_rows(lines: list[dict[str, Any]]) -> list[tuple[str, Any, Any]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines]


# ── category branch (AI suggestion / category booking) ──────────────────────────────────────────────────────────


def test_category_builds_expense_lines_with_extracted_vat_and_marks_the_bank_leg_as_settlement() -> None:
  lines = compute_proposal_lines({"amount": -123.45, "category": "expense_software", "vatTreatment": "standard_25"})
  # net 98.76 + VAT 24.69 = 123.45 (öre rounding preserved)
  assert lines == [L("debet", "5420", 98.76), L("debet", "2641", 24.69), L("kredit", "1930", 123.45, True)]
  assert sum_side(lines, "debet") == sum_side(lines, "kredit")


def test_category_applies_the_account_override_on_the_non_bank_side() -> None:
  lines = compute_proposal_lines({"amount": -100, "category": "expense_software", "vatTreatment": "standard_25", "accountOverride": "4010"})
  assert lines[0] == L("debet", "4010", 80)
  # The bank leg keeps the settlement flag, never the override.
  assert lines[2] == L("kredit", "1930", 100, True)


def test_category_builds_income_lines_with_output_vat_and_settlement_on_the_debit_bank_leg() -> None:
  lines = compute_proposal_lines({"amount": 106, "category": "income_services", "vatTreatment": "reduced_6"})
  assert lines == [L("debet", "1930", 106, True), L("kredit", "2631", 6), L("kredit", "3003", 100)]


def test_category_uses_the_sek_equivalent_magnitude_for_foreign_currency_transactions() -> None:
  lines = compute_proposal_lines({"amount": -100, "amountSek": 1150, "category": "expense_other", "vatTreatment": "standard_25"})
  bank = next(line for line in lines if line.get("settlement"))
  assert bank == L("kredit", "1930", 1150, True)
  assert sum_side(lines, "debet") == 1150


def test_category_adds_the_reverse_charge_offsetting_pair_for_expenses() -> None:
  lines = compute_proposal_lines({"amount": -1000, "category": "expense_other", "vatTreatment": "reverse_charge"})
  assert L("debet", "2645", 250) in lines
  assert L("kredit", "2614", 250) in lines


def test_category_shows_the_basis_pair_for_a_reverse_charge_exactly_as_the_engine_books_it() -> None:
  # #2919: the preview shows the basis pair the category path books.
  tx = make_transaction(amount=-1000)
  lines = compute_proposal_lines({"amount": -1000, "category": "expense_software", "vatTreatment": "reverse_charge", "entityType": "aktiebolag"})
  assert lines == [
    L("debet", "5420", 1000),
    L("kredit", "1930", 1000, True),
    L("debet", "2645", 250),
    L("kredit", "2614", 250),
    L("debet", "4535", 1000),
    L("kredit", "4598", 1000),
  ]
  engine = build_transaction_entry_lines(tx, build_mapping_result_from_category("expense_software", tx, True, "aktiebolag", "reverse_charge"))
  assert as_set(proposal_rows(lines)) == as_set(engine_rows(engine))


def test_category_puts_the_basis_on_the_chosen_kind_and_skips_it_on_a_basis_account_override() -> None:
  non_eu = compute_proposal_lines({"amount": -1000, "category": "expense_software", "vatTreatment": "reverse_charge", "reverseChargeKind": "non_eu_services"})
  assert L("debet", "4531", 1000) in non_eu
  on_basis = compute_proposal_lines({"amount": -1000, "category": "expense_software", "vatTreatment": "reverse_charge", "accountOverride": "4535"})
  assert [line["account"] for line in on_basis] == ["4535", "1930", "2645", "2614"]


def test_category_returns_no_lines_without_a_category() -> None:
  assert compute_proposal_lines({"amount": -100}) == []


def test_category_balances_12_percent_amounts_that_break_independently_rounded_net_and_vat() -> None:
  # 102.06 at 12 %: the VAT is exactly 10.935, roundOre takes it up to 10.94; the net is 102.06 - 10.94 = 91.12.
  lines = compute_proposal_lines({"amount": -102.06, "category": "expense_representation"})
  assert lines == [L("debet", "6072", 91.12), L("debet", "2641", 10.94), L("kredit", "1930", 102.06, True)]
  assert sum_side(lines, "debet") == sum_side(lines, "kredit")


@pytest.mark.parametrize("amount", [-1250, 1250, -102.06, 102.06])
@pytest.mark.parametrize("treatment", ["standard_25", "reduced_12", "reduced_6", "reverse_charge", "export", "exempt"])
@pytest.mark.parametrize("category", ["expense_software", "expense_representation", "income_services", "income_products", "income_other"])
def test_category_proposes_what_the_posting_path_books_on_a_refund_too(category: str, treatment: str, amount: float) -> None:
  tx = make_transaction(amount=amount)
  mapping = build_mapping_result_from_category(category, tx, True, "aktiebolag", treatment)
  proposed = compute_proposal_lines({"amount": amount, "category": category, "vatTreatment": treatment, "entityType": "aktiebolag"})
  booked = build_transaction_entry_lines(tx, mapping)
  assert as_set(proposal_rows(proposed)) == as_set(engine_rows(booked))
  assert sum_side(proposed, "debet") == sum_side(proposed, "kredit")


def test_category_books_no_vat_for_an_explicit_exempt_deviation() -> None:
  lines = compute_proposal_lines({"amount": -1000, "category": "expense_other", "vatTreatment": "exempt", "accountOverride": "2350"})
  assert lines == [L("debet", "2350", 1000), L("kredit", "1930", 1000, True)]


# ── template branch (static review template) ───────────────────────────────────────────────────────────────────


def test_template_builds_an_expense_from_the_pair_with_vat_rate() -> None:
  lines = compute_proposal_lines({"amount": -125, "templateDebitAccount": "6212", "templateCreditAccount": "1930", "templateVatRate": 0.25})
  assert lines == [L("debet", "6212", 100), L("debet", "2641", 25), L("kredit", "1930", 125, True)]


def test_template_builds_an_income_booking_with_rate_mapped_output_vat_account() -> None:
  lines = compute_proposal_lines({"amount": 112, "templateDebitAccount": "1930", "templateCreditAccount": "3002", "templateVatRate": 0.12})
  assert lines == [L("debet", "1930", 112, True), L("kredit", "3002", 100), L("kredit", "2621", 12)]


def test_template_builds_the_full_reverse_charge_verifikation() -> None:
  lines = compute_proposal_lines(
    {
      "amount": -1000,
      "templateDebitAccount": "6540",
      "templateCreditAccount": "1930",
      "templateVatRate": 0,
      "templateVatTreatment": "reverse_charge",
      "templateSupplierType": "eu_business",
    }
  )
  assert lines == [
    L("debet", "6540", 1000),
    L("kredit", "1930", 1000, True),
    L("debet", "2645", 250),
    L("kredit", "2614", 250),
    L("debet", "4535", 1000),
    L("kredit", "4598", 1000),
  ]
  assert sum_side(lines, "debet") == sum_side(lines, "kredit")


def test_template_skips_the_basbelopp_pair_when_the_debit_account_is_a_basis_account() -> None:
  lines = compute_proposal_lines(
    {
      "amount": -1000,
      "templateDebitAccount": "4535",
      "templateCreditAccount": "1930",
      "templateVatTreatment": "reverse_charge",
      "templateSupplierType": "eu_business",
    }
  )
  assert [line["account"] for line in lines] == ["4535", "1930", "2645", "2614"]


def test_template_rounds_the_fiktiv_moms_exact_half_up() -> None:
  # 8.62 * 0.25 = 2.155 stored as 2.1549999...: netVat takes the exact half up to 2.16 (vat-entries.ts at f55bc8614).
  lines = compute_proposal_lines(
    {
      "amount": -8.62,
      "templateDebitAccount": "6540",
      "templateCreditAccount": "1930",
      "templateVatTreatment": "reverse_charge",
      "templateSupplierType": "eu_business",
    }
  )
  assert next(line for line in lines if line["account"] == "2645")["amount"] == Decimal("2.16")
  assert next(line for line in lines if line["account"] == "2614")["amount"] == Decimal("2.16")


def test_template_balances_12_percent_amounts_via_net_by_subtraction() -> None:
  lines = compute_proposal_lines({"amount": -100.94, "templateDebitAccount": "5831", "templateCreditAccount": "1930", "templateVatRate": 0.12})
  assert lines == [L("debet", "5831", 90.12), L("debet", "2641", 10.82), L("kredit", "1930", 100.94, True)]
  assert sum_side(lines, "debet") == sum_side(lines, "kredit")


# ── legacy counterparty pair branch ─────────────────────────────────────────────────────────────────────────────


def test_legacy_emits_the_fiktiv_moms_pair_and_the_basbelopp_pair_for_a_reverse_charge_pair() -> None:
  lines = compute_proposal_lines(
    {"amount": -12500, "templateDebitAccount": "6540", "templateCreditAccount": "1930", "templateVatTreatment": "reverse_charge", "counterpartyLegacy": True}
  )
  assert lines == [
    L("debet", "6540", 12500),
    L("kredit", "1930", 12500, True),
    L("debet", "2645", 3125),
    L("kredit", "2614", 3125),
    L("debet", "4535", 12500),
    L("kredit", "4598", 12500),
  ]
  assert sum_side(lines, "debet") == sum_side(lines, "kredit")


def test_legacy_mirrors_both_reverse_charge_pairs_for_a_refund_like_the_engine() -> None:
  template = make_categorization_template(debit_account="6540", credit_account="1930", vat_treatment="reverse_charge")
  tx = make_transaction(amount=1000)
  lines = compute_proposal_lines(
    {"amount": 1000, "templateDebitAccount": "6540", "templateCreditAccount": "1930", "templateVatTreatment": "reverse_charge", "counterpartyLegacy": True}
  )
  assert lines == [
    L("debet", "1930", 1000, True),
    L("kredit", "6540", 1000),
    L("kredit", "2645", 250),
    L("debet", "2614", 250),
    L("kredit", "4535", 1000),
    L("debet", "4598", 1000),
  ]
  engine = build_transaction_entry_lines(
    tx, build_mapping_result_from_counterparty_template(CounterpartyTemplateMatch(template, "exact_alias", 0.8), tx, "aktiebolag")
  )
  assert as_set(proposal_rows(lines)) == as_set(engine_rows(engine))


def test_legacy_extracts_input_vat_from_the_treatment_for_a_normal_expense_pair() -> None:
  lines = compute_proposal_lines(
    {"amount": -125, "templateDebitAccount": "6212", "templateCreditAccount": "1930", "templateVatTreatment": "standard_25", "counterpartyLegacy": True}
  )
  assert lines == [L("debet", "6212", 100), L("debet", "2641", 25), L("kredit", "1930", 125, True)]


def test_legacy_books_income_learned_pairs_gross_without_vat_legs() -> None:
  lines = compute_proposal_lines(
    {"amount": 1250, "templateDebitAccount": "1930", "templateCreditAccount": "3001", "templateVatTreatment": "standard_25", "counterpartyLegacy": True}
  )
  assert lines == [L("debet", "1930", 1250, True), L("kredit", "3001", 1250)]


def test_legacy_mirrors_a_refund_against_an_expense_learned_pair_incl_the_vat_leg() -> None:
  lines = compute_proposal_lines(
    {"amount": 125, "templateDebitAccount": "6212", "templateCreditAccount": "1930", "templateVatTreatment": "standard_25", "counterpartyLegacy": True}
  )
  assert lines == [L("debet", "1930", 125, True), L("kredit", "6212", 100), L("kredit", "2641", 25)]
  assert sum_side(lines, "debet") == sum_side(lines, "kredit")


def test_legacy_mirrors_an_outgoing_repayment_against_an_income_learned_pair_gross() -> None:
  lines = compute_proposal_lines(
    {"amount": -500, "templateDebitAccount": "1930", "templateCreditAccount": "3001", "templateVatTreatment": "standard_25", "counterpartyLegacy": True}
  )
  assert lines == [L("debet", "3001", 500), L("kredit", "1930", 500, True)]


# ── resolveTemplateAccountsForEntity ───────────────────────────────────────────────────────────────────────────

OWNER_TEMPLATE = {"debit_account": "2013", "credit_account": "1930", "debit_account_ab": "2893"}


def test_resolve_keeps_ef_accounts_for_enskild_firma() -> None:
  assert resolve_template_accounts_for_entity(OWNER_TEMPLATE, "enskild_firma") == {"debitAccount": "2013", "creditAccount": "1930"}


def test_resolve_translates_the_owner_account_to_2890_for_an_ideell_forening() -> None:
  assert resolve_template_accounts_for_entity(OWNER_TEMPLATE, "ideell_forening") == {"debitAccount": "2890", "creditAccount": "1930"}


def test_resolve_substitutes_ab_accounts_for_aktiebolag_falling_back_per_side() -> None:
  assert resolve_template_accounts_for_entity(OWNER_TEMPLATE, "aktiebolag") == {"debitAccount": "2893", "creditAccount": "1930"}


@PROPOSAL_LINES_HEAD
def test_resolve_books_the_skattekonto_on_2012_for_an_enskild_firma_that_runs_it_there_and_moves_nothing_else() -> None:
  # PH 175
  deposit = {"debit_account": "1630", "credit_account": "1930"}
  assert resolve_accounts(deposit, "enskild_firma", "2012") == {"debitAccount": "2012", "creditAccount": "1930"}
  assert resolve_accounts(OWNER_TEMPLATE, "enskild_firma", "2012") == resolve_template_accounts_for_entity(OWNER_TEMPLATE, "enskild_firma")


# ── line pattern branch (counterparty template) ────────────────────────────────────────────────────────────────

PATTERN = [
  {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25},
  {"account": "6212", "type": "business", "side": "debit", "ratio": 1},
]
INCOME_PATTERN = [
  {"account": "2611", "type": "vat", "side": "credit", "vat_rate": 0.25},
  {"account": "3001", "type": "business", "side": "credit", "ratio": 1},
]
THIRDS = [{"account": a, "type": "business", "side": "debit", "ratio": 0.333} for a in ("6110", "6212", "6991")]
OVER = [{"account": a, "type": "business", "side": "debit", "ratio": 0.3334} for a in ("6110", "6212", "6991")]
HALF = [{"account": a, "type": "business", "side": "debit", "ratio": 0.5} for a in ("6110", "6212")]


def test_pattern_builds_settlement_vat_and_business_lines() -> None:
  lines = compute_proposal_lines({"amount": -1000, "linePattern": PATTERN})
  assert lines == [L("kredit", "1930", 1000, True), L("debet", "2641", 200), L("debet", "6212", 800)]
  assert sum_side(lines, "debet") == sum_side(lines, "kredit")


def test_pattern_respects_a_custom_settlement_account() -> None:
  lines = compute_proposal_lines({"amount": -1000, "linePattern": PATTERN, "settlementAccount": "1932"})
  assert lines[0] == L("kredit", "1932", 1000, True)


def test_pattern_books_an_expense_settlement_on_the_template_learned_credit_account() -> None:
  lines = compute_proposal_lines({"amount": -1250, "linePattern": PATTERN, "templateDebitAccount": "4010", "templateCreditAccount": "2440"})
  assert lines[0] == L("kredit", "2440", 1250, True)
  assert sum_side(lines, "debet") == sum_side(lines, "kredit")


def test_pattern_books_an_income_settlement_on_the_template_learned_debit_account() -> None:
  lines = compute_proposal_lines({"amount": 1250, "linePattern": INCOME_PATTERN, "templateDebitAccount": "1510", "templateCreditAccount": "3001"})
  assert lines[0] == L("debet", "1510", 1250, True)


def test_pattern_mirror_swaps_the_learned_pair_for_a_refund_settlement() -> None:
  lines = compute_proposal_lines({"amount": 1000, "linePattern": PATTERN, "templateDebitAccount": "4010", "templateCreditAccount": "2440"})
  assert lines[0] == L("debet", "2440", 1000, True)
  assert sum_side(lines, "debet") == sum_side(lines, "kredit")


def test_pattern_falls_back_to_the_swappable_1930_default_when_the_learned_pair_is_absent() -> None:
  lines = compute_proposal_lines({"amount": -1000, "linePattern": PATTERN})
  assert lines[0] == L("kredit", "1930", 1000, True)


def test_pattern_books_the_ore_rounding_difference_on_3740() -> None:
  lines = compute_proposal_lines({"amount": -100, "linePattern": THIRDS})
  # 3 x 33.30 = 99.90, diff 0.10 lands on 3740 on the business side.
  assert L("debet", "3740", 0.1) in lines
  assert sum_side(lines, "debet") == sum_side(lines, "kredit")


def test_pattern_books_an_over_allocating_diff_on_3740_opposite_the_business_side() -> None:
  lines = compute_proposal_lines({"amount": -100, "linePattern": OVER})
  # 3 x 33.34 = 100.02 over-allocates by 0.02: 3740 offsets on the credit side (#1898).
  assert L("kredit", "3740", 0.02) in lines
  assert sum_side(lines, "debet") == 100.02
  assert sum_side(lines, "kredit") == 100.02


def test_pattern_balances_a_normalized_50_50_pattern_on_an_odd_ore_amount() -> None:
  lines = compute_proposal_lines({"amount": -100.03, "linePattern": HALF})
  # 50.015 rounds to 50.02 twice: ratios that sum to exactly 1 still over-allocate.
  assert L("debet", "6110", 50.02) in lines
  assert L("kredit", "3740", 0.01) in lines
  assert sum_side(lines, "debet") == sum_side(lines, "kredit")


def test_pattern_mirrors_the_over_allocation_rounding_leg_on_a_refund() -> None:
  lines = compute_proposal_lines({"amount": 100, "linePattern": OVER})
  assert L("kredit", "6110", 33.34) in lines
  assert L("debet", "3740", 0.02) in lines
  assert sum_side(lines, "debet") == sum_side(lines, "kredit")


def test_pattern_keeps_the_3740_leg_in_byte_parity_with_the_engine_across_0_01_to_50_kr() -> None:
  template = make_categorization_template(debit_account="6110", credit_account="1930", line_pattern=HALF)
  match = CounterpartyTemplateMatch(template, "exact_alias", 0.9)
  for ore in range(1, 5001):
    amount = -(ore / 100)
    tx = make_transaction(amount=amount)
    engine = build_mapping_result_from_counterparty_template(match, tx, "enskild_firma")
    proposal = compute_proposal_lines({"amount": amount, "linePattern": HALF})
    engine_rounding = next((line for line in engine["vat_lines"] if line["account_number"] == "3740"), None)
    proposal_rounding = next((line for line in proposal if line["account"] == "3740"), None)
    if engine_rounding is not None:
      debit = to_double(engine_rounding["debit_amount"])
      assert proposal_rounding == L("debet" if debit > 0 else "kredit", "3740", debit or to_double(engine_rounding["credit_amount"])), f"amount {amount}"
    else:
      assert proposal_rounding is None, f"amount {amount}"
    assert sum_side(proposal, "debet") == sum_side(proposal, "kredit"), f"amount {amount}"


def test_pattern_handles_income_patterns_with_the_settlement_on_the_debit_side() -> None:
  lines = compute_proposal_lines({"amount": 1250, "linePattern": INCOME_PATTERN})
  assert lines == [L("debet", "1930", 1250, True), L("kredit", "2611", 250), L("kredit", "3001", 1000)]


def test_pattern_mirrors_a_sign_mismatched_pattern_like_the_engine() -> None:
  lines = compute_proposal_lines({"amount": 1000, "linePattern": PATTERN})
  assert lines == [L("debet", "1930", 1000, True), L("kredit", "2641", 200), L("kredit", "6212", 800)]
  assert sum_side(lines, "debet") == sum_side(lines, "kredit")


def test_pattern_ignores_ratio_on_vat_type_entries_when_allocating() -> None:
  mixed = [
    {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25, "ratio": 0.5},
    {"account": "6212", "type": "business", "side": "debit", "ratio": 1},
  ]
  lines = compute_proposal_lines({"amount": -1000, "linePattern": mixed})
  assert [line["account"] for line in lines] == ["1930", "2641", "6212"]
  assert sum_side(lines, "debet") == sum_side(lines, "kredit")


# ── proposalLinesToFormLines ───────────────────────────────────────────────────────────────────────────────────

FORM_SOURCE = [L("debet", "5420", 98.76), L("debet", "2641", 24.69), L("kredit", "1930", 123.45, True)]


def test_form_maps_sides_to_debit_and_credit_strings_with_two_decimal_formatting() -> None:
  assert proposal_lines_to_form_lines(FORM_SOURCE) == [
    {"account_number": "5420", "debit_amount": "98.76", "credit_amount": "", "line_description": ""},
    {"account_number": "2641", "debit_amount": "24.69", "credit_amount": "", "line_description": ""},
    {"account_number": "1930", "debit_amount": "", "credit_amount": "123.45", "line_description": ""},
  ]


@PROPOSAL_LINES_HEAD
def test_form_writes_the_radtext_on_the_business_and_moms_lines_and_the_bank_text_on_the_bank_leg() -> None:
  form = proposal_lines_to_form_lines(FORM_SOURCE, {"lineDescription": "Anthropic", "settlementLineDescription": "Företagskonto"})
  assert [line["line_description"] for line in form] == ["Anthropic", "Anthropic", "Företagskonto"]


@PROPOSAL_LINES_HEAD
def test_form_writes_the_radtext_on_the_reverse_charge_moms_and_basis_legs_too() -> None:
  form = proposal_lines_to_form_lines(
    [
      L("debet", "5420", 2053.6),
      L("debet", "4535", 2053.6),
      L("kredit", "4598", 2053.6),
      L("debet", "2645", 513.4),
      L("kredit", "2614", 513.4),
      L("kredit", "1930", 2053.6, True),
    ],
    {"lineDescription": "Anthropic", "settlementLineDescription": "Företagskonto"},
  )
  assert [line["line_description"] for line in form] == ["Anthropic"] * 5 + ["Företagskonto"]


@PROPOSAL_LINES_HEAD
def test_form_puts_no_bank_text_on_a_learned_non_cash_money_leg_only_the_radtext() -> None:
  form = proposal_lines_to_form_lines(
    [L("debet", "2440", 500), L("kredit", "1510", 500, True)],
    {"settlementAccount": "1930", "lineDescription": "Kund AB", "settlementLineDescription": "Företagskonto"},
  )
  assert (form[1]["account_number"], form[1]["line_description"]) == ("1510", "Kund AB")


def test_form_formats_whole_amounts_with_trailing_zeros() -> None:
  assert proposal_lines_to_form_lines([L("debet", "6212", 100)])[0]["debit_amount"] == "100.00"


def test_form_swaps_a_literal_1930_settlement_leg_to_the_resolved_cash_account() -> None:
  form = proposal_lines_to_form_lines(FORM_SOURCE, {"settlementAccount": "1932"})
  assert form[2]["account_number"] == "1932"
  assert form[0]["account_number"] == "5420"


@PROPOSAL_LINES_HEAD
def test_form_swaps_a_learned_19xx_settlement_leg_to_the_resolved_cash_account() -> None:
  # applySettlementAccount parity, crm#1046: a counterparty template learned on another of the company's cash accounts;
  # the engine books the bank leg on the transaction's own ledger.
  form = proposal_lines_to_form_lines([L("debet", "6570", 5.48), L("kredit", "1934", 5.48, True)], {"settlementAccount": "1932"})
  assert form[1]["account_number"] == "1932"
  assert form[0]["account_number"] == "6570"


def test_form_never_rewrites_a_learned_non_cash_settlement_leg() -> None:
  # A legacy counterparty template can settle against 2440 (payables): applySettlementAccount moves only a cash-ledger
  # bank leg, so the prefill keeps the learned account too.
  learned = [L("debet", "6212", 100), L("kredit", "2440", 100, True)]
  assert proposal_lines_to_form_lines(learned, {"settlementAccount": "1932"})[1]["account_number"] == "2440"


def test_form_stamps_currency_metadata_on_the_settlement_leg_only() -> None:
  form = proposal_lines_to_form_lines(FORM_SOURCE, {"settlementAccount": "1930", "currency": "EUR", "foreignAmount": 10.5, "exchangeRate": 11.7571})
  assert form[2]["account_number"] == "1930"
  assert form[2]["currency"] == "EUR"
  assert form[2]["amount_in_currency"] == 10.5
  assert form[2]["exchange_rate"] == 11.7571
  assert "currency" not in form[0]
  assert "currency" not in form[1]


def test_form_adds_no_currency_metadata_for_sek_transactions() -> None:
  form = proposal_lines_to_form_lines(FORM_SOURCE, {"settlementAccount": "1930", "currency": "SEK"})
  assert "currency" not in form[2]
  assert "amount_in_currency" not in form[2]


def test_form_round_trips_proposal_lines_into_balanced_form_lines() -> None:
  form = proposal_lines_to_form_lines(FORM_SOURCE, {"settlementAccount": "1932"})
  debit_total = sum(float(line["debit_amount"]) if line["debit_amount"] else 0.0 for line in form)
  credit_total = sum(float(line["credit_amount"]) if line["credit_amount"] else 0.0 for line in form)
  assert round_ore_double(debit_total) == round_ore_double(credit_total)


def test_form_formats_like_to_fixed() -> None:
  """Not a TS case: `toFixed(2)` rounds the double's exact value half up, which `f'{x:.2f}'` (half even) does not."""
  form = proposal_lines_to_form_lines([L("debet", "6212", 0.125), L("debet", "6212", 1e21), L("debet", "6212", -0.0)])
  # roundOre(0.125) is 0.13 already; 1e21 prints as String(x); -0 prints 0.00.
  assert [row["debit_amount"] for row in form] == ["0.13", "1e+21", "0.00"]


# ── vatAmountSek: the underlag's moms over the rate ────────────────────────────────────────────────────────────


def test_vat_amount_moves_the_difference_between_the_vat_leg_and_the_net_leg_keeping_the_gross() -> None:
  base_input = {"amount": -546, "category": "expense_representation", "vatTreatment": "reduced_12", "entityType": "aktiebolag"}
  base = compute_proposal_lines(base_input)
  assert next(line for line in base if line["side"] == "debet" and line["account"].startswith("264"))["amount"] == Decimal("58.5")
  lines = compute_proposal_lines({**base_input, "vatAmountSek": 73.17})
  assert next(line for line in lines if line["side"] == "debet" and line["account"].startswith("264"))["amount"] == Decimal("73.17")
  assert next(line for line in lines if line["side"] == "debet" and not line["account"].startswith("264"))["amount"] == Decimal("472.83")
  assert sum_side(lines, "debet") == sum_side(lines, "kredit")
  assert sum_side(lines, "kredit") == 546


def test_vat_amount_leaves_lines_without_a_rate_based_vat_leg_alone() -> None:
  lines = [L("debet", "5420", 100), L("kredit", "1930", 100, True), L("debet", "2645", 25), L("kredit", "2614", 25)]
  assert apply_vat_amount_to_lines(lines, 10, True) is lines
  assert apply_vat_amount_to_lines(lines, 0, True) is lines


def test_vat_amount_refuses_a_moms_that_would_eat_the_whole_net() -> None:
  lines = [L("debet", "6071", 487.5), L("debet", "2641", 58.5), L("kredit", "1930", 546, True)]
  assert apply_vat_amount_to_lines(lines, 546, True) is lines


# ── staticTemplateToFormLines ──────────────────────────────────────────────────────────────────────────────────


def form_sum(lines: list[dict[str, Any]], side: str) -> float:
  total = 0.0
  for line in lines:
    total += float(line[side]) if line[side] else 0.0
  return round_ore_double(total)


def test_static_books_an_expense_template_with_its_vat_out_of_the_total_balanced() -> None:
  template = get_template_by_id("travel_transport")
  assert template is not None
  lines = static_template_to_form_lines(template, 376, "aktiebolag")
  assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines] == [
    ("5810", "354.72", ""),
    ("2641", "21.28", ""),
    ("1930", "", "376.00"),
  ]
  assert form_sum(lines, "debit_amount") == form_sum(lines, "credit_amount")


def test_static_books_an_income_template_as_money_in() -> None:
  template = get_template_by_id("revenue_standard_25")
  assert template is not None
  lines = static_template_to_form_lines(template, 1250, "aktiebolag")
  assert next(line for line in lines if line["account_number"] == "1930")["debit_amount"] == "1250.00"
  assert next(line for line in lines if line["account_number"] == "3001")["credit_amount"] == "1000.00"
  assert next(line for line in lines if line["account_number"] == "2611")["credit_amount"] == "250.00"


def test_static_books_a_transfer_template_as_its_two_legs_no_vat() -> None:
  template = get_template_by_id("financial_tax_account")
  assert template is not None
  assert static_template_to_form_lines(template, 5000, "aktiebolag") == [
    {"account_number": "1630", "debit_amount": "5000.00", "credit_amount": "", "line_description": ""},
    {"account_number": "1930", "debit_amount": "", "credit_amount": "5000.00", "line_description": ""},
  ]


def test_static_returns_nothing_for_a_non_positive_total() -> None:
  template = get_template_by_id("travel_transport")
  assert template is not None
  assert static_template_to_form_lines(template, 0) == []
