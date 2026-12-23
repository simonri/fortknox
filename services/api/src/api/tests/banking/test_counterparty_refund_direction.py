"""Port of src/lib/transactions/__tests__/counterparty-refund-direction.test.ts (8): money in from a counterpart the
company has booked as a cost (crm#1598), a supplier's refund or credit. The booking already mirrors such a match
(build_mapping_result_from_counterparty_template); the row's proposal showed the learned expense legs, as a habit that
could book with one click. One decision (contradicts_learned_direction) drives them all.

The decision is bookkeeping's (counterparty-templates.ts), the proposal and its flags are category-suggestions.ts' and
propose.ts' (banking.delta.17 and .19), its why is proposal.ts' and the assistant's slate is agent's: each case is
strict behind_pin on the file it waits for, the slate needs_stub.
"""

from typing import Any
from uuid import UUID

import pytest
from api.agent import service as agent
from api.bookkeeping import counterparty_templates
from api.bookkeeping.proposal import categorize_body_for, why_key_for, why_text_sv
from api.bookkeeping.service import CounterpartyTemplateMatch
from api.tests.banking.categorize_fakes import set_settings
from api.tests.bookkeeping.counterparty_db import insert_template
from api.tests.fixtures.accounted_rows import make_categorization_template, make_transaction
from api.tests.port_manifest import behind_pin
from api.transactions import propose
from api.transactions.category_suggestions import build_counterparty_suggestion
from api.transactions.direct_booking import DIRECT_BOOKING_ON, books_without_review, review_reason
from sqlalchemy.ext.asyncio import AsyncSession

decision = behind_pin("files", "src/lib/bookkeeping/counterparty-templates.ts", "contradictsLearnedDirection, the one decision")
mirrored = behind_pin("files", "src/lib/transactions/category-suggestions.ts", "a counterpart matched against its learned direction is proposed mirrored")

# A software subscription learned as a reverse-charge cost, booked often enough to be a habit.
SOFTWARE = make_categorization_template(
  counterparty_name="anthropic",
  debit_account="5420",
  credit_account="1930",
  vat_treatment="reverse_charge",
  occurrence_count=9,
  mode="propose",
  source="user_approved",
)
REFUND_ROW = make_transaction(id="tx-refund", amount=766.7, description="ANTHROPIC* CLA")
PURCHASE_ROW = make_transaction(id="tx-purchase", amount=-766.7, description="ANTHROPIC* CLA")


def contradicts(template: dict[str, Any], amount: float) -> bool:
  return bool(counterparty_templates.contradicts_learned_direction(template, amount))  # type: ignore[attr-defined]


def refund_suggestion() -> dict[str, Any]:
  return build_counterparty_suggestion(SOFTWARE, 0.95, direction_mismatch=True)


def legs(s: Any) -> tuple[str, str]:
  return s["debit_account"], s["credit_account"]


@decision
class TestContradictsLearnedDirection:
  def test_flags_money_in_on_an_expense_learned_template_and_money_out_on_an_income_learned_one(self) -> None:
    assert contradicts(SOFTWARE, 766.7) is True
    assert contradicts(SOFTWARE, -766.7) is False
    sale = {"debit_account": "1930", "credit_account": "3041", "line_pattern": None}
    assert contradicts(sale, -200) is True
    assert contradicts(sale, 200) is False

  def test_never_flags_a_template_of_unknown_direction_a_transfer_between_two_cash_ledgers(self) -> None:
    transfer = {"debit_account": "1930", "credit_account": "1940", "line_pattern": None}
    assert contradicts(transfer, 500) is False
    assert contradicts(transfer, -500) is False

  def test_reads_a_multi_line_pattern_off_its_business_lines(self) -> None:
    pattern = {
      "debit_account": "5420",
      "credit_account": "1930",
      "line_pattern": [
        {"account": "5420", "side": "debit", "type": "business", "ratio": 0.6},
        {"account": "5410", "side": "debit", "type": "business", "ratio": 0.4},
        {"account": "2641", "side": "debit", "type": "vat", "vat_rate": 0.25},
      ],
    }
    assert contradicts(pattern, 100) is True
    assert contradicts(pattern, -100) is False


class TestBuildCounterpartySuggestionOnARefund:
  @mirrored
  def test_shows_the_legs_the_booking_posts_the_bank_debited_the_cost_account_reduced(self) -> None:
    booked = counterparty_templates.build_mapping_result_from_counterparty_template(
      CounterpartyTemplateMatch(template=SOFTWARE, match_method="exact_normalized", confidence=0.95),
      REFUND_ROW,
      "aktiebolag",
    )
    assert booked["direction_mismatch"] is True
    assert legs(refund_suggestion()) == legs(booked) == ("1930", "5420")

  @mirrored
  def test_is_marked_a_likely_refund_still_books_through_the_learned_counterpart_and_never_without_a_review(self) -> None:
    refund = refund_suggestion()
    assert (refund["direction_mismatch"], refund["requires_review"]) == (True, True)
    assert categorize_body_for(refund)["counterparty_template_id"] == SOFTWARE["id"]
    # Nine bookings the other way settle nothing about money coming in.
    assert books_without_review(refund) is False
    assert review_reason(refund, DIRECT_BOOKING_ON) == "evidence"

  @behind_pin("files", "src/lib/bookkeeping/proposal.ts", "the why of a likely refund")
  def test_says_why_to_a_person_and_an_agent(self) -> None:
    refund = {"source": "counterparty", "seen_count": 9, "direction_mismatch": True}
    assert why_key_for(refund) == {"key": "rec_why_counterparty_refund", "values": {"count": 9}}
    assert "troligen en återbetalning eller kreditering" in why_text_sv(refund)

  @pytest.mark.needs_stub("api.agent.service.candidate_from_proposal")
  def test_says_why_to_the_assistants_slate(self) -> None:
    candidate = agent.candidate_from_proposal(refund_suggestion())
    assert "trolig återbetalning" in candidate["matchReason"]
    # The account the slate reasons over is still the cost account the refund reduces.
    assert candidate["account"] == "5420"

  def test_leaves_a_purchase_from_the_same_counterpart_exactly_as_before(self) -> None:
    purchase = build_counterparty_suggestion(SOFTWARE, 0.95)
    assert "direction_mismatch" not in purchase
    assert purchase["requires_review"] is False
    assert legs(purchase) == ("5420", "1930")
    assert books_without_review(purchase) is True
    assert why_text_sv(purchase) == "Bokförd så 9 gånger tidigare"


@pytest.mark.asyncio
async def test_proposes_the_counterpart_the_real_matcher_finds(session: AsyncSession, company: UUID) -> None:
  # Not in the TS suite, which mocks the matcher everywhere: the mock's shape hid that the port read a match as a dict.
  await set_settings(session, company, entity_type="aktiebolag")
  learned = await insert_template(session, company, counterparty_name="anthropic", counterparty_aliases=[], debit_account="5420", occurrence_count=9)
  found = await propose.propose_for_transactions(session, company, [{**PURCHASE_ROW, "merchant_name": "Anthropic"}], with_reads=False)
  (purchase,) = [p for p in found["proposals"]["tx-purchase"] if p["source"] == "counterparty"]
  assert purchase["booking"] == {"kind": "counterparty", "counterparty_template_id": learned["id"]}
  assert legs(purchase) == ("5420", "1930")


@pytest.mark.asyncio
@behind_pin("files", "src/lib/transactions/propose.ts", "the row decides against the stored template")
async def test_mirrors_and_flags_the_counterpart_on_the_refund_row_only(session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  match = CounterpartyTemplateMatch(template=SOFTWARE, match_method="exact_normalized", confidence=0.95)

  async def matches(*_args: Any, **_kwargs: Any) -> dict[str, CounterpartyTemplateMatch]:
    return {"tx-refund": match, "tx-purchase": match}

  monkeypatch.setattr(counterparty_templates, "find_counterparty_templates_batch", matches)
  await set_settings(session, company, entity_type="aktiebolag")
  found = await propose.propose_for_transactions(session, company, [REFUND_ROW, PURCHASE_ROW], with_reads=False)
  refund, purchase = (next(p for p in found["proposals"][tx] if p["source"] == "counterparty") for tx in ("tx-refund", "tx-purchase"))
  assert (refund["direction_mismatch"], refund["requires_review"], *legs(refund)) == (True, True, "1930", "5420")
  assert "direction_mismatch" not in purchase
  assert legs(purchase) == ("5420", "1930")
