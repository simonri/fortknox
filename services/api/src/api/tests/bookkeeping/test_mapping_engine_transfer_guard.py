"""lib/bookkeeping/__tests__/mapping-engine-transfer-guard.test.ts (issue #1643 problem 4): an own-account "transfer"
whose counter leg IS the settlement account is not a transfer; the engine falls through to normal categorization.

detectOwnAccountTransfer, booking-templates and counterparty-templates are replaced as the TS mocked them; the
mapping_rules read is the real query (no rows for the seeded company). Two extra cases pin the query itself: the
system rules (company_id NULL) apply to every company, another company's rules never do.
"""

from typing import Any

import pytest
from api.bookkeeping import booking_templates, counterparty_templates, mapping_engine
from api.bookkeeping.mapping_engine import evaluate_mapping_rules
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs
from api.tests.bookkeeping.mapping_fakes import insert_rule, make_transaction
from api.tests.fixtures.pg import seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Detector:
  def __init__(self) -> None:
    self.transfer: dict[str, Any] | None = None


@pytest.fixture
def detector(monkeypatch: pytest.MonkeyPatch) -> Detector:
  fake_currency_owner_stubs(monkeypatch)
  state = Detector()

  async def detect_own_account_transfer(*_: Any) -> dict[str, Any] | None:
    return state.transfer

  async def find_counterparty_template(*_: Any) -> None:
    return None

  monkeypatch.setattr(mapping_engine, "detect_own_account_transfer", detect_own_account_transfer)
  monkeypatch.setattr(counterparty_templates, "find_counterparty_template", find_counterparty_template)
  monkeypatch.setattr(booking_templates, "find_matching_templates", lambda *_: [])
  return state


async def test_books_a_genuine_transfer_when_the_counter_differs_from_the_settlement_account(session: AsyncSession, detector: Detector) -> None:
  s = await seed_company(session)
  detector.transfer = {"counterCashAccountId": "ca-eur", "counterLedgerAccount": "1932", "counterCurrency": "SEK", "pairTransactionId": None}
  result = await evaluate_mapping_rules(session, s.company_id, make_transaction(amount=-1000, currency="SEK"), "enskild_firma", "1930")
  assert (result["debit_account"], result["credit_account"]) == ("1932", "1930")


async def test_falls_through_when_the_counter_equals_the_settlement_account(session: AsyncSession, detector: Detector) -> None:
  s = await seed_company(session)
  detector.transfer = {"counterCashAccountId": "ca-self", "counterLedgerAccount": "1940", "counterCurrency": "SEK", "pairTransactionId": None}
  result = await evaluate_mapping_rules(session, s.company_id, make_transaction(amount=217.04, currency="SEK"), "enskild_firma", "1940")
  assert result["debit_account"] == "1940"
  assert result["credit_account"] != "1940"


async def test_system_rules_apply_and_another_company_s_rules_never_do(session: AsyncSession, detector: Detector) -> None:
  s = await seed_company(session)
  other = await seed_company(session)
  await insert_rule(session, other.company_id, merchant_pattern="ICA", debit_account="4010", priority=1, rule_type="merchant_name")
  await insert_rule(session, None, merchant_pattern="ICA", debit_account="5410", priority=50, rule_type="merchant_name")
  result = await evaluate_mapping_rules(session, s.company_id, make_transaction(amount=-299, merchant_name="ICA Maxi"), "enskild_firma")
  assert result["debit_account"] == "5410"
