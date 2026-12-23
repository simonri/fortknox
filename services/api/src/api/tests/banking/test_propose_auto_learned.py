"""Port of src/lib/transactions/__tests__/propose-auto-learned.test.ts (17).

propose_for_transactions and the company's auto-learned mapping rows ("Learned: <merchant>", source 'auto') under
BOOKING_PRECEDENT_COMPANY_IDS. Off: the row proposes and books by one click as before. On: the row proposes nothing, a row a
person described and a system default still do, and the assistant's read that then stands first on the row never books without a
review.

The cases whose rule propose.ts gained at f55bc8614 over bookkeeping's mapping-engine.ts and counterparty-templates.ts are
strict behind_pin on propose.ts (banking.delta.19); what the log records of the offers waits for agent.api.26."""

from typing import Any

import pytest
from api.agent.suggestion_log.classify import offered_suggestions
from api.tests.banking.propose_world import DESCRIBED, ProposeWorld, shape, world
from api.tests.port_manifest import behind_pin
from api.transactions.category_suggestions import row_proposal
from api.transactions.direct_booking import DIRECT_BOOKING_ON, review_reason

__all__ = ["world"]

pytestmark = pytest.mark.asyncio

ON = behind_pin("files", "src/lib/transactions/propose.ts", "a company whose auto-learned rows are not read")
PAUSED = behind_pin("files", "src/lib/transactions/propose.ts", "a paused counterparty rule silences the learned row beside it")
LOG = pytest.mark.needs_stub("api.agent.suggestion_log.classify.offered_suggestions")
SYSTEM = {"system": True, "rule_name": "System: Nordverk", "priority": 80, "debit_account": "6110"}


async def nordverk(world: ProposeWorld, name: str = "Nordverk") -> dict[str, Any]:
  return await world.row(name, -299, document_id=await world.document())


def reason(proposals: list[dict[str, Any]]) -> str | None:
  first = row_proposal(proposals)
  assert first is not None
  return review_reason(first, DIRECT_BOOKING_ON)


class TestSwitchOffAnAutoLearnedRowProposesAsBefore:
  async def offers(self, world: ProposeWorld) -> tuple[str, list[dict[str, Any]]]:
    await world.rule()
    tx = await nordverk(world)
    await world.sure_read(tx)
    return tx["id"], await world.of(tx)

  async def test_leads_the_row_and_books_by_one_click_ahead_of_a_sure_read(self, world: ProposeWorld) -> None:
    tx_id, proposals = await self.offers(world)
    assert shape(proposals) == [("rule", "equipment_small"), ("assistant", f"assistant:{tx_id}")]
    assert (proposals[0]["rule_own"], proposals[0]["rule_requires_review"], float(proposals[0]["confidence"])) == (True, False, 0.95)
    assert reason(proposals) is None
    # The read below it carries no mark.
    assert "replaces_learned_rule" not in proposals[1]

  @LOG
  async def test_the_log_carries_no_mark_either(self, world: ProposeWorld) -> None:
    tx_id, proposals = await self.offers(world)
    assert [(s["source"], s["source_id"], s["evidence"]) for s in offered_suggestions(proposals)["suggestions"]] == [
      ("rule", "equipment_small", {"rule_own": True, "rule_requires_review": False}),
      ("assistant", f"assistant:{tx_id}", {"has_underlag": True}),
    ]


class TestSwitchOnAnAutoLearnedRowProposesNothing:
  @pytest.fixture(autouse=True)
  def _on(self, world: ProposeWorld) -> None:
    world.precedents_for(world.company)

  @ON
  async def test_the_row_has_no_proposal_from_it(self, world: ProposeWorld) -> None:
    await world.rule()
    assert await world.of(await nordverk(world)) == []

  @ON
  async def test_the_read_that_then_stands_first_never_books_by_one_click(self, world: ProposeWorld) -> None:
    await world.rule()
    tx = await nordverk(world)
    await world.sure_read(tx)
    proposals = await world.of(tx)
    assert shape(proposals) == [("assistant", f"assistant:{tx['id']}")]
    [read] = proposals
    assert (read["has_underlag"], read["confidence"], read["replaces_learned_rule"]) == (True, 0.9, True)
    assert reason(proposals) == "evidence"

  @LOG
  async def test_and_the_log_says_why(self, world: ProposeWorld) -> None:
    await world.rule()
    tx = await nordverk(world)
    await world.sure_read(tx)
    assert offered_suggestions(await world.of(tx))["suggestions"][0]["evidence"] == {"has_underlag": True, "replaces_learned_rule": True}

  async def test_a_sure_read_on_a_row_no_auto_learned_row_matched_books_by_one_click_as_before(self, world: ProposeWorld) -> None:
    await world.rule(merchant_pattern="Annan")
    tx = await nordverk(world)
    await world.sure_read(tx)
    proposals = await world.of(tx)
    assert shape(proposals) == [("assistant", f"assistant:{tx['id']}")]
    assert "replaces_learned_rule" not in proposals[0]
    assert reason(proposals) is None

  @ON
  async def test_a_row_a_person_described_still_leads_and_books_by_one_click(self, world: ProposeWorld) -> None:
    await world.rule()
    await world.rule(**DESCRIBED)
    tx = await nordverk(world)
    await world.sure_read(tx)
    proposals = await world.of(tx)
    assert shape(proposals) == [("rule", "office_supplies_general"), ("assistant", f"assistant:{tx['id']}")]
    assert (proposals[0]["rule_own"], float(proposals[0]["confidence"])) == (True, 0.98)
    assert reason(proposals) is None

  @ON
  async def test_a_system_default_still_proposes_into_a_review(self, world: ProposeWorld) -> None:
    await world.rule()
    await world.rule(**SYSTEM)
    proposals = await world.of(await nordverk(world))
    assert shape(proposals) == [("rule", "office_supplies_general")]
    assert proposals[0]["rule_own"] is False
    assert reason(proposals) == "evidence"

  async def test_another_company_keeps_its_auto_learned_rows(self, world: ProposeWorld) -> None:
    world.precedents_for("company-2")
    await world.rule()
    assert shape(await world.of(await nordverk(world))) == [("rule", "equipment_small")]


@pytest.mark.parametrize("on", [False, True])
async def test_a_described_row_beside_an_auto_learned_one_leads_with_the_same_booking(world: ProposeWorld, on: bool) -> None:
  world.precedents_for(*([world.company] if on else []))
  await world.rule()
  await world.rule(**DESCRIBED)
  proposals = await world.of(await nordverk(world))
  first = row_proposal(proposals)
  assert first is not None
  assert (first["source"], first["template_id"], first["rule_own"]) == ("rule", "office_supplies_general", True)
  assert reason(proposals) is None


class TestACounterpartyRuleTheCompanyPausedSilencesTheLearnedRowBesideIt:
  """The booking that learns a counterparty rule writes an auto-learned row beside it; the Regler page shows the rule only, and
  a paused rule matches nothing."""

  @PAUSED
  async def test_the_learned_row_proposes_nothing_for_the_row_and_no_one_click(self, world: ProposeWorld) -> None:
    await world.rule()
    await world.switched_off("nordverk")
    assert "rule" not in [source for source, _ in shape(await world.of(await nordverk(world)))]

  async def test_a_paused_rule_one_letter_from_the_name_silences_nothing_the_link_is_the_name_never_a_fuzzy_match(self, world: ProposeWorld) -> None:
    await world.rule()
    await world.switched_off("nordverq")
    assert shape(await world.of(await nordverk(world))) == [("rule", "equipment_small")]

  @PAUSED
  async def test_a_payout_learned_on_money_in_books_by_one_click_until_its_rule_is_paused_then_proposes_nothing(self, world: ProposeWorld) -> None:
    payout = await world.row("Shop payout", 8180.1, description="Shop payout 000123", original_description="Shop payout 000123")
    await world.rule(merchant_pattern="Shop payout", rule_name="Learned: Shop payout", debit_account="1930", credit_account="3001")

    def of_the_rule(proposals: list[dict[str, Any]]) -> tuple[Any, Any, Any]:
      first = row_proposal(proposals)
      return (first["source"], first["credit_account"], first["rule_own"]) if first else (None, None, None)

    before = await world.of(payout)
    assert of_the_rule(before) == ("rule", "3001", True)
    assert reason(before) is None

    # A paused rule of the same counterparty learned the other way round (its fees, money out) leaves it.
    await world.switched_off("shop payout", debit_account="6570", credit_account="1930")
    assert of_the_rule(await world.of(payout)) == ("rule", "3001", True)

    await world.resume_rules()
    await world.switched_off("shop payout", debit_account="1930", credit_account="3001")
    assert "rule" not in [source for source, _ in shape(await world.of(payout))]

  @PAUSED
  async def test_a_row_learned_after_the_pause_proposes_nothing_either_resuming_the_rule_brings_it_back(self, world: ProposeWorld) -> None:
    # The rule's own created_at is now, after the pause.
    await world.rule()
    await world.switched_off("nordverk")
    tx = await nordverk(world)
    assert await world.of(tx) == []
    await world.resume_rules()
    assert shape(await world.of(tx)) == [("rule", "equipment_small")]

  @PAUSED
  async def test_a_row_a_person_described_still_leads_and_books_by_one_click(self, world: ProposeWorld) -> None:
    await world.rule()
    await world.rule(**DESCRIBED)
    await world.switched_off("nordverk")
    proposals = await world.of(await nordverk(world))
    assert shape(proposals) == [("rule", "office_supplies_general")]
    assert proposals[0]["rule_own"] is True
    assert reason(proposals) is None

  @PAUSED
  async def test_a_system_default_still_proposes_into_a_review(self, world: ProposeWorld) -> None:
    await world.rule()
    await world.rule(**SYSTEM)
    await world.switched_off("nordverk")
    proposals = await world.of(await nordverk(world))
    assert shape(proposals) == [("rule", "office_supplies_general")]
    assert reason(proposals) == "evidence"

  async def test_a_paused_rule_of_another_counterparty_silences_nothing(self, world: ProposeWorld) -> None:
    await world.rule()
    await world.switched_off("sydkraft")
    assert shape(await world.of(await nordverk(world))) == [("rule", "equipment_small")]

  async def test_a_failed_read_of_the_switched_off_rules_leaves_the_learned_row_as_stored(self, world: ProposeWorld) -> None:
    await world.rule()
    await world.switched_off("nordverk")
    world.fail_switched_off_reads()
    assert shape(await world.of(await nordverk(world))) == [("rule", "equipment_small")]

  @ON
  async def test_a_company_whose_learned_rows_are_not_read_makes_no_read_of_the_switched_off_rules_by_name(self, world: ProposeWorld) -> None:
    world.precedents_for(world.company)
    by_name = world.count_reads("read_switched_off_rules_by_name")
    by_row = world.count_reads("find_switched_off_counterparty_rules")
    await world.rule()
    await world.switched_off("nordverk")
    await world.propose(await world.row("Annan", -1))
    # Only the precedent path's read of the switched-off rules, by the row.
    assert (len(by_name), len(by_row)) == (0, 1)
