"""Port of src/lib/transactions/__tests__/propose-precedent.test.ts (23, with its tables as parameters).

propose_for_transactions and the company's own earlier booking of a counterparty (source 'precedent', booking-precedent.ts),
under BOOKING_PRECEDENT_COMPANY_IDS.

Off: the proposals, their order, what the log records and the one-click decision are what they were, and neither the precedent
read nor the read of switched-off rules by the row is made (only their names, for the learned rows:
test_propose_auto_learned.py).

On: the precedent leads the row exactly when no counterparty rule matches it (active or switched off), no rule of the company's
own proposes for it and the books hold an earlier booking that says one account; it never books by one click; its count is
logged. Which stored rows are an earlier booking at all is booking_precedents' answer (tests/pg/booking-precedents.pg.test.ts),
faked by propose_world as the TS mocked the RPC.

What the port does not hold yet is strict behind_pin on propose.ts (banking.delta.19); what the log records of the offers waits
for agent.api.26."""

from typing import Any

import pytest
from api.agent import service as agent
from api.agent.suggestion_log.classify import offered_suggestions
from api.bookkeeping.mapping_engine import evaluate_mapping_rules
from api.bookkeeping.proposal import account_proposal
from api.tests.banking.propose_world import DESCRIBED, ProposeWorld, shape, world
from api.tests.fixtures.accounted_rows import make_categorization_template
from api.tests.port_manifest import behind_pin
from api.transactions.category_suggestions import row_proposal
from api.transactions.direct_booking import DIRECT_BOOKING_ON, review_reason, review_required

__all__ = ["world"]

pytestmark = pytest.mark.asyncio

PRECEDENT = behind_pin("files", "src/lib/transactions/propose.ts", "a row no rule answers leads with the company's own earlier booking")
LOG = pytest.mark.needs_stub("api.agent.suggestion_log.classify.offered_suggestions")

type Line = tuple[str, Any, Any]

BANK: Line = ("1930", 0, 500)
SYSTEM = {"system": True, "rule_name": "System: Nordverk", "priority": 80, "debit_account": "6110"}


def earlier(*lines: Line, amount: Any = -500, transaction_id: str = "earlier") -> dict[str, Any]:
  """One earlier booked bank row of the counterparty, as booking_precedents answers it."""
  return {
    "transaction_id": transaction_id,
    "date": "2026-06-01",
    "amount": amount,
    "journal_entry_id": "entry",
    "settlement_ledger": None,
    "lines": [{"account": account, "debit": debit, "credit": credit} for account, debit, credit in lines],
  }


def software() -> dict[str, Any]:
  return earlier(("5420", 400, 0), ("2641", 100, 0), BANK)


def sale() -> dict[str, Any]:
  return earlier(("1930", 500, 0), ("3001", 0, 400), ("2611", 0, 100), amount=500)


def counterparty_rule(name: str) -> dict[str, Any]:
  return make_categorization_template(
    id=f"tpl-{name}", counterparty_name=name, counterparty_aliases=[name], debit_account="6200", credit_account="1930", occurrence_count=5
  )


def sources(proposals: list[dict[str, Any]]) -> list[str]:
  return [source for source, _ in shape(proposals)]


def reason(proposals: list[dict[str, Any]]) -> str | None:
  first = row_proposal(proposals)
  assert first is not None
  return review_reason(first, DIRECT_BOOKING_ON)


class TestSwitchOffNothingChanges:
  async def scene(self, world: ProposeWorld) -> list[dict[str, Any]]:
    """A row with an auto-learned rule and a sure read, one with a counterparty rule, and one no rule knows. The books hold
    earlier bookings of every row, and a rule is switched off: neither is read."""
    rows = [await world.row("Nordverk", document_id=await world.document()), await world.row("Sydkraft"), await world.row("Vattenverket")]
    await world.rule()
    await world.sure_read(rows[0])
    world.match(rows[1], counterparty_rule("sydkraft"))
    world.booked = {"Nordverk": [software()], "Sydkraft": [software()], "Vattenverket": [software()]}
    await world.switched_off("vattenverket")
    return rows

  async def test_the_proposals_their_order_and_the_one_click_decision_are_the_ones_before(self, world: ProposeWorld) -> None:
    ruled, matched, bare = await self.scene(world)
    proposals = (await world.propose(ruled, matched, bare))["proposals"]
    assert shape(proposals[ruled["id"]]) == [("rule", "equipment_small"), ("assistant", f"assistant:{ruled['id']}")]
    assert shape(proposals[matched["id"]]) == [("counterparty", "counterparty:tpl-sydkraft")]
    # No rule knows the row: the catalog's keyword match is all it has.
    assert shape(proposals[bare["id"]]) == [("catalog", "premises_electricity")]
    assert [reason(proposals[tx["id"]]) for tx in (ruled, matched, bare)] == [None, None, "evidence"]

  @LOG
  async def test_the_logged_list_is_the_one_before(self, world: ProposeWorld) -> None:
    ruled, matched, bare = await self.scene(world)
    proposals = (await world.propose(ruled, matched, bare))["proposals"]
    assert [(s["source"], s["source_id"], s["rank"], s["evidence"]) for s in offered_suggestions(proposals[ruled["id"]])["suggestions"]] == [
      ("rule", "equipment_small", 0, {"rule_own": True, "rule_requires_review": False}),
      ("assistant", f"assistant:{ruled['id']}", 1, {"has_underlag": True}),
    ]
    assert [(s["source"], s["source_id"], s["evidence"]) for s in offered_suggestions(proposals[matched["id"]])["suggestions"]] == [
      ("counterparty_template", "counterparty:tpl-sydkraft", {"seen_count": 5, "rule_mode": "propose"})
    ]

  @behind_pin("files", "src/lib/transactions/propose.ts", "the switched-off rules are read by name beside the learned rows")
  async def test_makes_neither_the_precedent_read_nor_the_read_of_switched_off_rules_by_the_row(self, world: ProposeWorld) -> None:
    rows = await self.scene(world)
    by_row, by_name = world.count_reads("find_switched_off_counterparty_rules"), world.count_reads("read_switched_off_rules_by_name")
    await world.propose(*rows)
    assert world.asked == []
    # Only the read by name, which the learned rows are read beside.
    assert (len(by_row), len(by_name)) == (0, 1)

  async def test_the_switch_of_another_company_leaves_this_one_exactly_as_unset(self, world: ProposeWorld) -> None:
    rows = await self.scene(world)
    unset = await world.propose(*rows)
    world.precedents_for("company-2")
    assert await world.propose(*rows) == unset
    assert world.asked == []


class TestSwitchOnTheEarlierBookingLeadsWhereNoRuleProposes:
  @pytest.fixture(autouse=True)
  def _on(self, world: ProposeWorld) -> None:
    world.precedents_for(world.company)

  @PRECEDENT
  async def test_is_the_first_proposal_the_account_and_moms_of_the_most_recent_booking_with_the_count_that_agree(self, world: ProposeWorld) -> None:
    world.booked = {"Nordverk": [software(), software(), earlier(("6110", 500, 0), BANK)]}
    [first] = await world.of(await world.row("Nordverk"))
    expected = account_proposal(
      {
        "id": "precedent:5420",
        "source": "precedent",
        "account": "5420",
        "label": "Programvaror",
        "category": "expense_software",
        "vat_treatment": "standard_25",
        "amount": -500,
        "confidence": 0.54,
        "description": "Som förra gången: bokförd så 2 gånger tidigare",
      }
    )
    assert {**first, "confidence": round(float(first["confidence"]), 10)} == {**expected, "requires_review": True, "seen_count": 2}
    assert world.asked == [["Nordverk"]]

  @PRECEDENT
  async def test_never_books_by_one_click_however_many_bookings_agree(self, world: ProposeWorld) -> None:
    world.booked = {"Nordverk": [software() for _ in range(20)]}
    proposals = await world.of(await world.row("Nordverk"))
    first = row_proposal(proposals)
    assert first is not None
    assert (first["source"], proposals[0]["seen_count"]) == ("precedent", 20)
    assert review_reason(proposals[0], DIRECT_BOOKING_ON) == "evidence"
    # What the MCP suggestion tool answers as books_without_review.
    assert review_required(proposals[0], DIRECT_BOOKING_ON) is True
    # The assistant's candidate slate takes it as the counterparty's history.
    candidate = agent.candidate_from_proposal(proposals[0])
    assert (candidate["account"], candidate["vatTreatment"], candidate["source"]) == ("5420", "standard_25", "history")

  @LOG
  async def test_the_log_records_its_count(self, world: ProposeWorld) -> None:
    world.booked = {"Nordverk": [software() for _ in range(20)]}
    logged = offered_suggestions(await world.of(await world.row("Nordverk")))["suggestions"]
    assert [(s["source"], s["source_id"], s["rank"], s["evidence"]) for s in logged] == [("precedent", "precedent:5420", 0, {"seen_count": 20})]

  @PRECEDENT
  async def test_stands_ahead_of_a_system_default_a_sure_read_of_the_receipt_and_the_catalog_so_the_row_opens_a_review(self, world: ProposeWorld) -> None:
    tx = await world.row("Nordverk", document_id=await world.document())
    await world.rule(**SYSTEM)
    await world.sure_read(tx)
    world.booked = {"Nordverk": [software()]}
    proposals = await world.of(tx)
    assert shape(proposals) == [("precedent", "precedent:5420"), ("rule", "office_supplies_general"), ("assistant", f"assistant:{tx['id']}")]
    assert reason(proposals) == "evidence"
    # The read is not marked: no auto-learned row stood on this row.
    assert "replaces_learned_rule" not in proposals[2]

  @PRECEDENT
  async def test_stands_where_an_auto_learned_mapping_row_stood_and_the_read_below_it_is_marked(self, world: ProposeWorld) -> None:
    tx = await world.row("Nordverk", document_id=await world.document())
    await world.rule()
    await world.sure_read(tx)
    world.booked = {"Nordverk": [software()]}
    proposals = await world.of(tx)
    assert sources(proposals) == ["precedent", "assistant"]
    assert proposals[1]["replaces_learned_rule"] is True
    assert [review_reason(p, DIRECT_BOOKING_ON) for p in proposals] == ["evidence", "evidence"]

  @PRECEDENT
  async def test_passes_over_a_payment_that_settled_a_supplier_invoice_and_takes_the_next_older_ordinary_booking(self, world: ProposeWorld) -> None:
    world.booked = {"Nordverk": [earlier(("2440", 500, 0), BANK), software()]}
    proposals = await world.of(await world.row("Nordverk"))
    assert [(p["source"], p["template_id"], p.get("seen_count")) for p in proposals] == [("precedent", "precedent:5420", 1)]

  @PRECEDENT
  async def test_passes_over_a_payment_that_settled_a_customer_invoice_and_takes_the_next_older_ordinary_booking(self, world: ProposeWorld) -> None:
    world.booked = {"Nordverk": [earlier(("1930", 500, 0), ("1510", 0, 500), amount=500), sale()]}
    proposals = await world.of(await world.row("Nordverk", 500))
    assert [(p["source"], p["template_id"], p.get("seen_count")) for p in proposals] == [("precedent", "precedent:3001", 1)]

  @PRECEDENT
  async def test_a_clearing_proposal_still_leads_above_it(self, world: ProposeWorld) -> None:
    # Money in: the rows a clearing proposer is asked about.
    payout = await world.row("Nordverk", 500)
    clearing = account_proposal(
      {
        "id": "clearing:pos:card",
        "source": "clearing",
        "account": "1686",
        "label": "Kort från kassan",
        "category": "income_other",
        "vat_treatment": "exempt",
        "amount": 500,
        "confidence": 0.9,
      }
    )
    world.clearings = {payout["id"]: {**clearing, "requires_review": True}}
    world.booked = {"Nordverk": [sale()]}
    assert shape(await world.of(payout)) == [("clearing", "clearing:pos:card"), ("precedent", "precedent:3001")]

  @PRECEDENT
  async def test_asks_the_books_once_for_all_the_rows_and_only_about_rows_no_rule_answers(self, world: ProposeWorld) -> None:
    nordverk, sydkraft, vatten, again = [await world.row(name) for name in ("Nordverk", "Sydkraft", "Vattenverket", "Nordverk")]
    world.match(sydkraft, counterparty_rule("sydkraft"))
    world.booked = {"Nordverk": [software()], "Sydkraft": [software()], "Vattenverket": [earlier(("5020", 500, 0), BANK)]}
    proposals = (await world.propose(nordverk, sydkraft, vatten, again))["proposals"]
    assert world.asked == [["Nordverk", "Vattenverket"]]
    assert sources(proposals[nordverk["id"]]) == ["precedent"]
    assert sources(proposals[again["id"]]) == ["precedent"]
    first = proposals[vatten["id"]][0]
    assert (first["source"], first["template_id"], first["vat_treatment"]) == ("precedent", "precedent:5020", "exempt")
    assert sources(proposals[sydkraft["id"]]) == ["counterparty"]


class TestSwitchOnNeverOtherwise:
  """The cases whose list holds no precedent pass at the old pin too: they pin that none is offered."""

  @pytest.fixture(autouse=True)
  def _on(self, world: ProposeWorld) -> None:
    world.precedents_for(world.company)
    world.booked = {"Nordverk": [software(), software()]}

  async def test_a_counterparty_rule_matches_the_row_the_rule_proposes_the_books_are_not_asked(self, world: ProposeWorld) -> None:
    tx = await world.row("Nordverk")
    world.match(tx, counterparty_rule("nordverk"))
    assert sources(await world.of(tx)) == ["counterparty"]
    assert world.asked == []

  @pytest.mark.parametrize("state", [{}, {"occurrence_count": 1}], ids=["paused", "switched off"])
  async def test_the_counterparty_rule_is_switched_off_it_silences_the_precedent_too(self, world: ProposeWorld, state: dict[str, Any]) -> None:
    await world.switched_off("nordverk", **state)
    assert await world.of(await world.row("Nordverk")) == []
    assert world.asked == []

  @PRECEDENT
  async def test_a_switched_off_rule_of_another_counterparty_silences_nothing(self, world: ProposeWorld) -> None:
    await world.switched_off("sydkraft")
    assert sources(await world.of(await world.row("Nordverk"))) == ["precedent"]

  @PRECEDENT
  async def test_the_books_hold_no_earlier_booking_of_the_counterparty(self, world: ProposeWorld) -> None:
    world.booked = {}
    assert await world.of(await world.row("Nordverk")) == []
    assert world.asked == [["Nordverk"]]

  async def test_the_only_booking_is_the_row_itself(self, world: ProposeWorld) -> None:
    tx = await world.row("Nordverk")
    world.booked = {"Nordverk": [earlier(("5420", 500, 0), BANK, transaction_id=tx["id"])]}
    assert await world.of(tx) == []

  async def test_the_text_names_no_counterparty_the_books_are_not_asked(self, world: ProposeWorld) -> None:
    world.booked = {"INTERNET BET 4": [software()]}
    assert "precedent" not in sources(await world.of(await world.row("INTERNET BET 4", merchant_name=None)))
    assert world.asked == []

  @pytest.mark.parametrize(
    ("lines", "amount"),
    [((("2440", 500, 0), BANK), -500), ((("1930", 500, 0), ("1510", 0, 500)), 500)],
    ids=["a supplier invoice", "a customer invoice"],
  )
  async def test_the_only_earlier_booking_settled_an_invoice(self, world: ProposeWorld, lines: tuple[Line, ...], amount: int) -> None:
    world.booked = {"Nordverk": [earlier(*lines, amount=amount)]}
    assert await world.of(await world.row("Nordverk", amount)) == []

  async def test_the_earlier_booking_carries_several_business_accounts(self, world: ProposeWorld) -> None:
    world.booked = {"Nordverk": [earlier(("5420", 300, 0), ("6110", 200, 0), BANK)]}
    assert await world.of(await world.row("Nordverk")) == []

  async def test_a_rule_a_person_described_proposes_for_the_row_it_leads_and_books_by_one_click_as_before(self, world: ProposeWorld) -> None:
    await world.rule(**DESCRIBED)
    proposals = await world.of(await world.row("Nordverk"))
    assert shape(proposals) == [("rule", "office_supplies_general")]
    assert reason(proposals) is None
    assert world.asked == []

  async def test_a_payment_to_skatteverket_leads_with_the_skattekonto_and_gets_no_precedent(self, world: ProposeWorld) -> None:
    world.booked = {"Skatteverket": [earlier(("5890", 12000, 0), ("1930", 0, 12000), amount=-12000)]}
    proposals = await world.of(await world.row("Skatteverket", -12000))
    assert shape(proposals)[0] == ("catalog", "financial_tax_account")
    assert "precedent" not in sources(proposals)
    assert world.asked == []

  async def test_a_failed_read_of_the_books_leaves_the_list_as_it_is_without_them(self, world: ProposeWorld) -> None:
    await world.rule(**SYSTEM)
    world.booked = RuntimeError("timeout")
    assert sources(await world.of(await world.row("Nordverk"))) == ["rule"]

  async def test_a_failed_read_of_the_switched_off_rules_offers_no_precedent_at_all(self, world: ProposeWorld) -> None:
    world.fail_switched_off_reads()
    assert await world.of(await world.row("Nordverk")) == []
    assert world.asked == []


@pytest.mark.parametrize("on", [False, True])
async def test_a_row_with_a_described_rule_a_counterparty_rule_and_an_earlier_booking_both_engines(world: ProposeWorld, on: bool) -> None:
  """The proposals lead with the counterparty rule and then the described rule; evaluate_mapping_rules answers the described
  rule; neither takes the earlier booking."""
  world.precedents_for(*([world.company] if on else []))
  described = await world.rule(**DESCRIBED)
  await world.rule()
  world.booked = {"Nordverk": [software()]}
  tx = await world.row("Nordverk")
  world.match(tx, {**counterparty_rule("nordverk"), "vat_treatment": None}, 0.86)

  proposals = await world.of(tx)
  assert shape(proposals)[:2] == [("counterparty", "counterparty:tpl-nordverk"), ("rule", "office_supplies_general")]
  assert "precedent" not in sources(proposals)
  result: Any = await evaluate_mapping_rules(world.session, world.company, tx, "aktiebolag")
  assert str(result["rule"]["id"]) == described
  assert result["debit_account"] == "6110"
  assert world.asked == []
