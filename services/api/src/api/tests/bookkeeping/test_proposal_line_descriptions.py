"""lib/bookkeeping/__tests__/proposal-line-descriptions.test.ts: "Ändra rader" opens the manual form on the lines the
review showed; the business line carries the review's words, the money and moms legs stay empty."""

import pytest
from api.bookkeeping.proposal_lines import compute_proposal_lines, proposal_lines_to_form_lines
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_counterparty_owner_stubs(monkeypatch)


def representation_lines() -> list[dict]:
  return compute_proposal_lines(
    {"amount": -45, "amountSek": -45, "category": "expense_representation", "accountOverride": "7631", "vatTreatment": "reduced_12"}
  )


def test_fills_the_business_line_and_leaves_the_moms_and_money_legs_alone() -> None:
  form = proposal_lines_to_form_lines(representation_lines(), {"businessLineDescription": "Intern representation"})
  by_account = {line["account_number"]: line["line_description"] for line in form}
  assert by_account["7631"] == "Intern representation"
  assert by_account["2641"] == ""
  assert by_account["1930"] == ""


def test_leaves_every_line_empty_when_the_caller_has_no_words_for_it() -> None:
  assert all(line["line_description"] == "" for line in proposal_lines_to_form_lines(representation_lines()))


def test_keeps_a_reverse_charge_basis_leg_out_of_the_business_lines() -> None:
  rc = compute_proposal_lines(
    {
      "amount": -100,
      "amountSek": -100,
      "templateDebitAccount": "6570",
      "templateCreditAccount": "1930",
      "templateVatTreatment": "reverse_charge",
      "templateVatRate": 0.25,
    }
  )
  form = proposal_lines_to_form_lines(rc, {"businessLineDescription": "Stripe-avgifter"})
  assert [line["account_number"] for line in form if line["line_description"] != ""] == ["6570"]
