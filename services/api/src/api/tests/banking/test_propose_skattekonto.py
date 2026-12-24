"""Port of src/lib/transactions/__tests__/propose-skattekonto.test.ts (5): lead_with_skattekonto.

crm#1275: a payment to Skatteverket was offered 5890 with 25 % moms (a template learned from a booking undone two seconds
later) above the catalog's preliminary tax (2518), which itself ranked above 1630. The bank line only ever touches the
skattekonto (swedish-daily-bookkeeping, skattekonto-and-owner.md §1.1), so that proposal leads."""

from typing import Any

import pytest
from api.bookkeeping.booking_templates import get_template_by_id
from api.bookkeeping.proposal import account_proposal, proposal_from_template
from api.tests.fixtures.accounted_rows import make_categorization_template, make_transaction
from api.tests.port_manifest import behind_pin
from api.transactions.category_suggestions import build_counterparty_suggestion, get_suggested_templates, row_proposal
from api.transactions.direct_booking import books_without_review
from api.transactions.propose import lead_with_skattekonto

SKV_TEXT = "SKATTEVERKET     BG 0000050501055 Bg-bet. via internet"


def skv_payment(amount: Any = -12225) -> dict[str, Any]:
  return make_transaction(amount=amount, merchant_name=None, description=SKV_TEXT, original_description=SKV_TEXT)


LEARNED_TRAVEL = build_counterparty_suggestion(
  make_categorization_template(counterparty_name="skatteverket bg bgbet via internet", debit_account="5890", occurrence_count=2), 0.45
)


class TestLeadWithSkattekonto:
  @behind_pin("files", "src/lib/bookkeeping/booking-templates.ts", "the catalog books preliminary tax on 2518, not 2510")
  @pytest.mark.asyncio
  async def test_puts_insattning_skattekonto_first_where_the_catalog_ranked_preliminary_tax_first(self) -> None:
    tx = skv_payment()
    catalog = await get_suggested_templates(tx, "aktiebolag")
    assert catalog[0]["debit_account"] == "2518"

    led = lead_with_skattekonto(catalog, tx)

    assert {k: led[0][k] for k in ("template_id", "source", "debit_account", "vat_treatment")} == {
      "template_id": "financial_tax_account",
      "source": "catalog",
      "debit_account": "1630",
      "vat_treatment": None,
    }
    assert len([p for p in led if p["template_id"] == "financial_tax_account"]) == 1
    assert "2518" in [p["debit_account"] for p in led]
    first = row_proposal(led)
    assert first is not None and first["template_id"] == "financial_tax_account"

  def test_always_goes_to_a_review_the_catalog_never_books_on_its_own(self) -> None:
    [lead] = lead_with_skattekonto([], skv_payment())
    assert books_without_review(lead) is False

  def test_moves_a_learned_counterpart_and_the_assistant_below_it(self) -> None:
    assistant = account_proposal(
      {
        "id": "assistant:t1",
        "source": "assistant",
        "account": "2510",
        "label": "Skatteskulder",
        "category": "expense_other",
        "vat_treatment": "exempt",
        "amount": -12225,
        "confidence": 0.9,
      }
    )
    led = lead_with_skattekonto([LEARNED_TRAVEL, assistant], skv_payment())
    assert [p["template_id"] for p in led] == ["financial_tax_account", LEARNED_TRAVEL["template_id"], "assistant:t1"]

  def test_keeps_a_rule_of_the_companys_own_on_the_skattekonto_in_front_and_booking_on_its_own(self) -> None:
    template = get_template_by_id("financial_tax_account")
    assert template is not None
    own_rule = {**proposal_from_template(template, "rule", 0.9), "rule_own": True, "rule_requires_review": False}

    led = lead_with_skattekonto([LEARNED_TRAVEL, own_rule], skv_payment())

    assert led[0] is own_rule
    assert books_without_review(led[0]) is True
    assert len(led) == 2

  def test_leaves_other_rows_and_money_in_from_skatteverket_as_they_were(self) -> None:
    proposals = [LEARNED_TRAVEL]
    assert lead_with_skattekonto(proposals, make_transaction(merchant_name="Telia Sverige AB", amount=-500)) == proposals
    assert lead_with_skattekonto(proposals, skv_payment(4500)) == proposals
