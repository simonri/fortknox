"""lib/bookkeeping/__tests__/proposal-lines.test.ts: the client half of the proposal preview, resolving a template's
accounts for the legal form and handing proposal lines to the manual form.

The lines themselves are the server's (proposal-preview.test.ts, bookkeeping.api.15); proposal-lines.ts computes none
since f55bc8614, so the cases of computeProposalLines, the underlag moms override and staticTemplateToFormLines went with
them (bookkeeping.delta.21).
"""

from typing import Any

from api.bookkeeping.proposal_lines import proposal_lines_to_form_lines, resolve_template_accounts_for_entity
from api.money import from_double, round_ore_double


def L(side: str, account: str, amount: float, settlement: bool = False) -> dict[str, Any]:
  line: dict[str, Any] = {"side": side, "account": account, "amount": from_double(float(amount))}
  if settlement:
    line["settlement"] = True
  return line


# ── resolveTemplateAccountsForEntity ───────────────────────────────────────────────────────────────────────────

OWNER_TEMPLATE = {"debit_account": "2013", "credit_account": "1930", "debit_account_ab": "2893"}


def test_resolve_keeps_ef_accounts_for_enskild_firma() -> None:
  assert resolve_template_accounts_for_entity(OWNER_TEMPLATE, "enskild_firma") == {"debitAccount": "2013", "creditAccount": "1930"}


def test_resolve_translates_the_owner_account_to_2890_for_an_ideell_forening() -> None:
  assert resolve_template_accounts_for_entity(OWNER_TEMPLATE, "ideell_forening") == {"debitAccount": "2890", "creditAccount": "1930"}


def test_resolve_substitutes_ab_accounts_for_aktiebolag_falling_back_per_side() -> None:
  assert resolve_template_accounts_for_entity(OWNER_TEMPLATE, "aktiebolag") == {"debitAccount": "2893", "creditAccount": "1930"}


def test_resolve_books_the_skattekonto_on_2012_for_an_enskild_firma_that_runs_it_there_and_moves_nothing_else() -> None:
  # PH 175
  deposit = {"debit_account": "1630", "credit_account": "1930"}
  assert resolve_template_accounts_for_entity(deposit, "enskild_firma", "2012") == {"debitAccount": "2012", "creditAccount": "1930"}
  assert resolve_template_accounts_for_entity(OWNER_TEMPLATE, "enskild_firma", "2012") == resolve_template_accounts_for_entity(OWNER_TEMPLATE, "enskild_firma")


# ── proposalLinesToFormLines ───────────────────────────────────────────────────────────────────────────────────

FORM_SOURCE = [L("debet", "5420", 98.76), L("debet", "2641", 24.69), L("kredit", "1930", 123.45, True)]


def test_form_maps_sides_to_debit_and_credit_strings_with_two_decimal_formatting() -> None:
  assert proposal_lines_to_form_lines(FORM_SOURCE) == [
    {"account_number": "5420", "debit_amount": "98.76", "credit_amount": "", "line_description": ""},
    {"account_number": "2641", "debit_amount": "24.69", "credit_amount": "", "line_description": ""},
    {"account_number": "1930", "debit_amount": "", "credit_amount": "123.45", "line_description": ""},
  ]


def test_form_writes_the_radtext_on_the_business_and_moms_lines_and_the_bank_text_on_the_bank_leg() -> None:
  form = proposal_lines_to_form_lines(FORM_SOURCE, {"lineDescription": "Anthropic", "settlementLineDescription": "Företagskonto"})
  assert [line["line_description"] for line in form] == ["Anthropic", "Anthropic", "Företagskonto"]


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
