"""lib/bookkeeping/__tests__/mapping-engine-learned-dimensions.test.ts: a matched mapping rule wins the accounts, and
the counterparty template the transaction matches still lends its learned dimensions (dimensions D6).

The rule is a mapping_rules row; findCounterpartyTemplate is replaced as the TS replaced it (the real
buildMappingResultFromCounterpartyTemplate and buildTransactionEntryLines run).
"""

from typing import Any

import pytest
from api.bookkeeping import counterparty_templates
from api.bookkeeping.mapping_engine import evaluate_mapping_rules
from api.bookkeeping.service import CounterpartyTemplateMatch
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs
from api.tests.bookkeeping.mapping_fakes import insert_rule, make_transaction
from api.tests.fixtures.accounted_rows import make_categorization_template
from api.tests.fixtures.pg import seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Finder:
  def __init__(self) -> None:
    self.match: CounterpartyTemplateMatch | None = None
    self.calls = 0


@pytest.fixture
def finder(monkeypatch: pytest.MonkeyPatch) -> Finder:
  fake_counterparty_owner_stubs(monkeypatch)
  state = Finder()

  async def find_counterparty_template(*_: Any) -> CounterpartyTemplateMatch | None:
    state.calls += 1
    return state.match

  monkeypatch.setattr(counterparty_templates, "find_counterparty_template", find_counterparty_template)
  return state


def learned_rule(**overrides: Any) -> dict[str, Any]:
  return {
    "rule_name": "Learned: Clas Ohlson",
    "rule_type": "merchant_name",
    "priority": 10,
    "merchant_pattern": "Clas Ohlson",
    "debit_account": "5410",
    "credit_account": "1930",
    "risk_level": "NONE",
    "confidence_score": 0.95,
    "source": "auto",
    **overrides,
  }


def learned_template(**overrides: Any) -> dict[str, Any]:
  return make_categorization_template(
    **{
      "counterparty_name": "clas ohlson",
      "debit_account": "5410",
      "credit_account": "1930",
      "vat_treatment": None,
      "confidence": 0.9,
      "source": "user_approved",
      "default_dimensions": {"6": "P001"},
      **overrides,
    }
  )


EXPENSE = make_transaction(amount=-299, merchant_name="Clas Ohlson", counterparty_iban=None)


async def evaluate(session: AsyncSession, tx: dict[str, Any] = EXPENSE, rule: dict[str, Any] | None = None) -> Any:
  s = await seed_company(session)
  rule_id = await insert_rule(session, s.company_id, **(rule if rule is not None else learned_rule()))
  result = await evaluate_mapping_rules(session, s.company_id, tx, "aktiebolag")
  return result, rule_id


async def test_the_rule_books_the_accounts_and_the_template_bag_tags_its_business_line(session: AsyncSession, finder: Finder) -> None:
  finder.match = CounterpartyTemplateMatch(template=learned_template(), match_method="exact_alias", confidence=0.9)
  result, rule_id = await evaluate(session)
  assert result["rule"]["id"] == rule_id
  assert result["debit_account"] == "5410"
  assert result["dimensions"] == {"6": "P001"}
  lines = build_transaction_entry_lines(EXPENSE, result)
  assert next(line for line in lines if line["account_number"] == "5410").get("dimensions") == {"6": "P001"}
  assert next(line for line in lines if line["account_number"] == "1930").get("dimensions") is None


async def test_a_multi_line_template_lends_the_bag_of_its_business_line_on_the_rule_account(session: AsyncSession, finder: Finder) -> None:
  finder.match = CounterpartyTemplateMatch(
    template=learned_template(
      default_dimensions={},
      line_pattern=[
        {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25},
        {"account": "5410", "type": "business", "side": "debit", "ratio": 1, "dimensions": {"1": "KS01"}},
      ],
    ),
    match_method="exact_alias",
    confidence=0.9,
  )
  result, _ = await evaluate(session)
  assert result["dimensions"] == {"1": "KS01"}


async def test_lends_nothing_when_the_template_books_another_account(session: AsyncSession, finder: Finder) -> None:
  finder.match = CounterpartyTemplateMatch(template=learned_template(debit_account="6110"), match_method="exact_alias", confidence=0.9)
  result, _ = await evaluate(session)
  assert result.get("dimensions") is None


async def test_lends_nothing_from_a_template_under_its_own_confidence_bar(session: AsyncSession, finder: Finder) -> None:
  finder.match = CounterpartyTemplateMatch(template=learned_template(source="auto_learned"), match_method="fuzzy", confidence=0.5)
  result, _ = await evaluate(session)
  assert result.get("dimensions") is None


async def test_lends_nothing_to_money_flowing_the_other_way(session: AsyncSession, finder: Finder) -> None:
  finder.match = CounterpartyTemplateMatch(template=learned_template(), match_method="exact_alias", confidence=0.9)
  refund = make_transaction(amount=299, merchant_name="Clas Ohlson", counterparty_iban=None)
  result, _ = await evaluate(session, refund, learned_rule(debit_account="1930", credit_account="5410"))
  assert result.get("dimensions") is None


async def test_never_looks_for_a_bag_behind_a_private_rule(session: AsyncSession, finder: Finder) -> None:
  result, _ = await evaluate(session, EXPENSE, learned_rule(default_private=True))
  assert result.get("dimensions") is None
  assert finder.calls == 0


async def test_a_rule_without_a_matching_template_is_unchanged(session: AsyncSession, finder: Finder) -> None:
  result, _ = await evaluate(session)
  assert result["debit_account"] == "5410"
  assert "dimensions" not in result
