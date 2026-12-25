"""Port of src/lib/transactions/__tests__/propose-clearing.test.ts (3): propose_for_transactions and the clearing proposers. A
clearing proposal leads the row's list above the catalog and a learned counterpart, never books from the row, and a failing
proposer leaves the list as it was.

The TS mocked getSuggestedTemplates; here "Kontorshyra" is a word the catalog itself knows."""

import pytest
from api.bookkeeping.booking_templates import get_template_by_id
from api.bookkeeping.proposal import account_proposal, proposal_from_template
from api.tests.banking.propose_world import ProposeWorld, world
from api.transactions.category_suggestions import row_proposal
from api.transactions.direct_booking import books_without_review
from api.transactions.propose import lead_with_clearing

__all__ = ["world"]


def clearing(confidence: float = 0.9) -> dict:
  proposal = account_proposal(
    {
      "id": "clearing:pos:swish",
      "source": "clearing",
      "account": "1686",
      "label": "Swish från kassan",
      "category": "income_other",
      "vat_treatment": "exempt",
      "amount": 145.5,
      "confidence": confidence,
    }
  )
  return {**proposal, "requires_review": True}


def sources(proposals: list[dict]) -> list[str]:
  return [p["source"] for p in proposals]


@pytest.mark.asyncio
class TestProposeForTransactionsClearingProposals:
  async def test_puts_a_clearing_proposal_first_on_its_row_which_then_opens_a_review(self, world: ProposeWorld) -> None:
    swish = await world.row("Ränta", 145.5, merchant_name=None)
    purchase = await world.row("Kontorshyra", -200)
    without = (await world.propose(swish))["proposals"][swish["id"]]
    assert "catalog" in sources(without)
    world.cleared.clear()
    world.clearings = {swish["id"]: clearing()}

    proposals = (await world.propose(swish, purchase))["proposals"]

    assert proposals[swish["id"]] == [clearing(), *without]
    assert set(sources(proposals[purchase["id"]])) == {"catalog"}
    chip = row_proposal(proposals[swish["id"]])
    assert chip is not None
    assert chip["source"] == "clearing"
    assert books_without_review(chip) is False
    # Only the candidate row is asked about.
    assert world.cleared == [[swish["id"]]]

  async def test_keeps_the_list_as_it_was_when_a_proposer_fails(self, world: ProposeWorld) -> None:
    swish = await world.row("Ränta", 145.5, merchant_name=None)
    without = await world.of(swish)
    world.clearings = RuntimeError("pos tables down")
    assert await world.of(swish) == without
    assert set(sources(without)) == {"catalog"}


class TestLeadWithClearing:
  def test_leads_with_the_clearing_and_drops_an_older_copy_of_it(self) -> None:
    template = get_template_by_id("financial_tax_account")
    assert template is not None
    sale = proposal_from_template(template, "catalog", 0.3)
    assert lead_with_clearing([sale, clearing(0.1)], clearing()) == [clearing(), sale]
