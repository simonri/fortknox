"""Port of src/lib/transactions/__tests__/propose-contest.test.ts (7): the stored read as a check on a weak counterpart
match. The case behind it: a restaurant row wore a software vendor's account (matched on a shared city), while the read made
an hour earlier had looked at that very suggestion and booked the row elsewhere."""

from typing import Any

import pytest
from api.agent import service as agent
from api.tests.banking import assistant_fakes
from api.tests.fixtures.accounted_rows import make_categorization_template, make_transaction
from api.transactions.category_suggestions import build_counterparty_suggestion, get_suggested_templates, row_proposal
from api.transactions.direct_booking import books_without_review
from api.transactions.propose import contest_counterpart, merge_assistant_suggestion

TX = {"id": "tx-1", "amount": -473.63}


@pytest.fixture(autouse=True)
def _agent(monkeypatch: pytest.MonkeyPatch) -> None:
  assistant_fakes.install(monkeypatch)


def scene(
  *, method: str = "token_subset", template: dict[str, Any] | None = None, read_account: str | None = "5890", saw_counterpart: bool = True
) -> dict[str, Any]:
  """`read_account`: the account the read booked the row on, None when it found nothing. `saw_counterpart`: whether the
  counterpart was on the read's slate."""
  tmpl = make_categorization_template(
    **{
      "counterparty_name": "resend san francisco kortköputtag",
      "debit_account": "5420",
      "vat_treatment": "reverse_charge",
      "occurrence_count": 1,
      **(template or {}),
    }
  )
  counterpart = build_counterparty_suggestion(tmpl, 0.38)
  read: dict[str, Any] = {
    "transaction_id": TX["id"],
    "underlag_key": None,
    "has_underlag": False,
    "account": read_account,
    "category": "expense_travel",
    "vat_treatment": "exempt",
    "reverse_charge": False,
    "confidence": 0.2,
    "model_confidence": "low",
    "agreement": 0.67,
    "from_candidate": False,
    "reasoning": "En restaurang, inte programvara.",
    "candidates": [agent.candidate_from_proposal(counterpart)] if saw_counterpart else [],
    "model": "m",
  }
  assistant = agent.assistant_suggestion_from_read(read, TX, "aktiebolag")
  proposals = merge_assistant_suggestion([counterpart], assistant) if assistant else [counterpart]
  return {"list": proposals, "method": method, "template": tmpl, "read": read, "out": contest_counterpart(proposals, method, tmpl, read)}


def source(proposals: list[dict[str, Any]]) -> str | None:
  first = row_proposal(proposals)
  return first["source"] if first else None


class TestContestCounterpart:
  def test_takes_a_weak_match_off_the_row_when_the_read_saw_it_and_booked_the_row_elsewhere(self) -> None:
    out = scene()["out"]
    assert [(p["source"], p.get("contested", False)) for p in out] == [("counterparty", True), ("assistant", False)]
    # The row recommends nothing: the read takes the match down, it does not take its place.
    assert row_proposal(out) is None

  def test_leaves_the_match_alone_when_the_read_books_the_same_account(self) -> None:
    out = scene(read_account="5420")["out"]
    assert source(out) == "counterparty"
    assert not any(p.get("contested") for p in out)

  def test_contests_nothing_when_the_read_never_saw_the_counterpart_or_found_nothing(self) -> None:
    assert source(scene(saw_counterpart=False)["out"]) == "counterparty"
    assert source(scene(read_account=None)["out"]) == "counterparty"

  def test_counts_a_match_by_name_as_weak_only_until_the_counterpart_is_a_habit(self) -> None:
    assert source(scene(method="exact_normalized", template={"occurrence_count": 2})["out"]) is None
    assert source(scene(method="exact_normalized", template={"occurrence_count": 3})["out"]) == "counterparty"

  def test_never_contests_a_rule_the_person_set_to_book_on_its_own_matched_by_name(self) -> None:
    out = scene(method="exact_alias", template={"occurrence_count": 1, "mode": "auto"})["out"]
    assert source(out) == "counterparty"

  @pytest.mark.parametrize("method", ["token_subset", "fuzzy"])
  def test_treats_a_match_on_shared_words_or_a_near_spelling_as_weak_however_often_the_counterpart_was_booked(self, method: str) -> None:
    out = scene(method=method, template={"occurrence_count": 40, "mode": "auto"})["out"]
    assert row_proposal(out) is None
    # Not from the row, and not for an agent reading books_without_review either.
    assert books_without_review(out[0]) is False

  @pytest.mark.asyncio
  async def test_marks_only_the_counterpart_a_rule_or_a_catalog_match_beside_it_is_untouched(self) -> None:
    s = scene()
    catalog = await get_suggested_templates(make_transaction(description="Spotify", merchant_name="Spotify", amount=-119), "aktiebolag")
    assert catalog
    out = contest_counterpart([*s["list"], *catalog], s["method"], s["template"], s["read"])
    assert [p["source"] for p in out if p.get("contested")] == ["counterparty"]
