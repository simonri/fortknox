"""lib/bookkeeping/__tests__/proposal-line-descriptions.test.ts at f55bc8614: "Ändra rader" and Använd open the manual
form on the lines the review showed. Every line carries the review's own words for what the money was for, the moms and
reverse-charge basis legs too; the bank leg carries the bank's text.

The lineDescription / settlementLineDescription options arrive with proposal-lines.ts at head (bookkeeping.delta.21);
the cases that need them are behind that pin.
"""

from typing import Any

from api.bookkeeping.proposal_lines import proposal_lines_to_form_lines
from api.tests.port_manifest import behind_pin

LINE_DESCRIPTIONS_HEAD = behind_pin("files", "src/lib/bookkeeping/proposal-lines.ts", "every line carries the review's words, the bank leg the bank's text")

# Intern representation at 12 %, as the preview answers it.
LINES: list[dict[str, Any]] = [
  {"side": "debet", "account": "2641", "amount": 4.82},
  {"side": "debet", "account": "7631", "amount": 40.18},
  {"side": "kredit", "account": "1930", "amount": 45, "settlement": True},
]


@LINE_DESCRIPTIONS_HEAD
def test_fills_the_business_and_moms_lines_and_the_bank_leg_with_the_bank_text() -> None:
  form = proposal_lines_to_form_lines(LINES, {"lineDescription": "Intern representation", "settlementLineDescription": "Företagskonto"})
  by_account = {line["account_number"]: line["line_description"] for line in form}
  assert by_account["7631"] == "Intern representation"
  assert by_account["2641"] == "Intern representation"
  assert by_account["1930"] == "Företagskonto"


def test_leaves_every_line_empty_when_the_caller_has_no_words_for_it() -> None:
  assert all(line["line_description"] == "" for line in proposal_lines_to_form_lines(LINES))


@LINE_DESCRIPTIONS_HEAD
def test_fills_the_reverse_charge_moms_and_basis_legs_too() -> None:
  rc: list[dict[str, Any]] = [
    {"side": "debet", "account": "2645", "amount": 25},
    {"side": "kredit", "account": "2614", "amount": 25},
    {"side": "debet", "account": "4535", "amount": 100},
    {"side": "kredit", "account": "4598", "amount": 100},
    {"side": "debet", "account": "6570", "amount": 100},
    {"side": "kredit", "account": "1930", "amount": 100, "settlement": True},
  ]
  form = proposal_lines_to_form_lines(rc, {"lineDescription": "Stripe-avgifter"})
  assert [line["account_number"] for line in form if line["line_description"] == "Stripe-avgifter"] == ["2645", "2614", "4535", "4598", "6570"]
