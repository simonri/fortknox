"""Port of src/app/api/transactions/suggest-categories/__tests__/route.test.ts (15): POST
/transactions/suggest-categories.

Counterparty suggestions whose learned accounts reference an ORPHANED cash-account ledger are withheld (issue #1643
problem 4); a twin of the transaction's own row is rewritten to its settlement ledger. The TS mocked
findCounterpartyTemplatesBatch and loadCounterLegTopology (replaced the same way here, recording their calls) and
queued the transactions, mapping_rules and company_settings answers, which are database rows here. agent's loadReads
runs as its TS body (no stored read exists). Beside the proposals the route names the rows a booked salary run already
pays out (crm#1685): the matcher has its own tests (test_salary_run_payouts_lib.py) and is replaced here.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import counterparty_templates
from api.bookkeeping.service import CounterpartyTemplateMatch
from api.cash_accounts import service as cash_accounts
from api.cash_accounts.service import CounterLegContext
from api.models.user import User
from api.tests.banking.categorize_fakes import set_settings
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.ledger.conftest import anonymous
from api.tests.port_manifest import behind_pin
from api.transactions import salary_run_payouts
from api.transactions.salary_run_payouts import SalaryRunPayouts
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Topology:
  """Topology stub mirroring api.cash_accounts.service: orphan set + per-row context."""

  def __init__(self, orphaned: list[str], contexts: dict[str, tuple[str | None, list[str]]] | None = None) -> None:
    self.orphaned = set(orphaned)
    self._contexts = contexts or {}

  def context_for(self, cash_account_id: Any) -> CounterLegContext:
    found = self._contexts.get(str(cash_account_id)) if cash_account_id else None
    return CounterLegContext(found[0], set(found[1])) if found else CounterLegContext(None, set())


class Seams:
  def __init__(self) -> None:
    self.matches: dict[str, Any] = {}
    self.topology: Any = Topology([])
    self.topology_calls = 0
    self.payouts: Any = SalaryRunPayouts()
    self.payout_calls: list[Any] = []


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Seams:
  s = Seams()

  async def batch(session: Any, company_id: Any, transactions: Any) -> dict[str, Any]:
    return {tx: CounterpartyTemplateMatch(match_method="exact_alias", **match) for tx, match in s.matches.items()}

  async def topology(session: Any, company_id: Any) -> Any:
    s.topology_calls += 1
    return s.topology

  async def payouts(session: Any, company_id: Any, transactions: Any) -> Any:
    s.payout_calls.append((company_id, transactions))
    if isinstance(s.payouts, Exception):
      raise s.payouts
    return s.payouts

  monkeypatch.setattr(salary_run_payouts, "find_salary_run_payouts", payouts)
  monkeypatch.setattr(counterparty_templates, "find_counterparty_templates_batch", batch)
  monkeypatch.setattr(cash_accounts, "load_counter_leg_topology", topology)
  return s


def make_template(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "cpt-1",
    "user_id": None,
    "company_id": "company-1",
    "counterparty_name": "SEB",
    "counterparty_aliases": [],
    "debit_account": "1940",
    "credit_account": "1931",
    "vat_treatment": None,
    "vat_account": None,
    "category": None,
    "line_pattern": None,
    "occurrence_count": 3,
    "confidence": 0.9,
    "last_seen_date": "2026-07-01",
    "source": "auto_learned",
    "is_active": True,
    **overrides,
  }


async def tx(session: AsyncSession, company: UUID, user: User, amount: Any, description: str, cash_account_id: UUID | None = None) -> UUID:
  async with replica(session):
    return await insert_transaction(
      session, company, user.id, amount=amount, description=description, cash_account_id=cash_account_id, tx_date=date(2026, 7, 1)
    )


async def base(session: AsyncSession, company: UUID, user: User, amount: Any = 217.04, description: str = "Ränta", cash_account_id: UUID | None = None) -> UUID:
  """The rows the route always reads: the transaction and the company settings (no mapping rules)."""
  await set_settings(session, company, entity_type="aktiebolag")
  from decimal import Decimal

  return await tx(session, company, user, Decimal(str(amount)), description, cash_account_id)


def post(client: httpx.AsyncClient, tx_id: Any) -> Any:
  return client.post("/transactions/suggest-categories", json={"transaction_ids": [str(tx_id)]})


def suggestions(res: Any, tx_id: Any) -> list[dict[str, Any]]:
  return res.json()["template_suggestions"].get(str(tx_id)) or []


class TestSuggestCategories:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", "/transactions/suggest-categories", json={"transaction_ids": [str(uuid4())]})
    assert res.status_code == 401

  async def test_returns_400_without_transaction_ids(self, client: httpx.AsyncClient, company: UUID, seams: Seams) -> None:
    res = await client.post("/transactions/suggest-categories", json={"transaction_ids": []})
    assert res.status_code == 400
    assert seams.payout_calls == []

  async def test_answers_the_company_s_one_click_switch_with_the_proposals(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t = await base(session, company, user, -100, "Kontorsbolaget")
    await set_settings(session, company, direct_booking_enabled=False)
    res = await post(client, t)
    assert res.status_code == 200
    assert res.json()["direct_booking"] == {"enabled": False}

  async def test_a_learned_counterpart_says_whether_its_rule_asks_for_a_review(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    # No TS case here: with the switch answered, the page books in one click what these flags allow.
    t = await base(session, company, user, -1200, "Hyra")
    seams.matches = {str(t): {"template": make_template(debit_account="5010", credit_account="1930", source="sie_import"), "confidence": 0.9}}
    [learned] = [s for s in suggestions(await post(client, t), t) if s["source"] == "counterparty"]
    assert (learned["rule_import_unconfirmed"], learned["rule_always_review"]) == (True, False)

  async def test_withholds_a_counterparty_suggestion_whose_learned_accounts_hit_an_orphaned_ledger(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t = await base(session, company, user)
    seams.matches = {str(t): {"template": make_template(), "confidence": 0.9}}
    seams.topology = Topology(["1931"])
    res = await post(client, t)
    assert res.status_code == 200
    # The TS asserted no `cp:` id, a prefix the ids never carry (COUNTERPARTY_PREFIX is "counterparty:"): the
    # counterpart suggestion itself is what must be absent.
    assert not any(s["source"] == "counterparty" for s in suggestions(res, t))

  async def test_keeps_a_template_whose_stale_bank_leg_is_a_twin_of_the_live_row_shown_on_the_settlement_ledger(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    # Transaction on the live 1940 row; the template was learned as 5010 / 1931 before the reconnect moved the
    # account. The commit guard rewrites 1931 to 1940 and books it, so the suggestion is offered the same way.
    live = uuid4()
    t = await base(session, company, user, -1200, "Hyra", live)
    seams.matches = {str(t): {"template": make_template(debit_account="5010", credit_account="1931"), "confidence": 0.9}}
    seams.topology = Topology(["1931"], {str(live): ("1940", ["1931"])})
    res = await post(client, t)
    assert res.status_code == 200
    rows = suggestions(res, t)
    assert any(s["debit_account"] == "5010" and s["credit_account"] == "1940" for s in rows)
    assert not any(s["credit_account"] == "1931" for s in rows)

  async def test_rewrites_a_both_active_twin_leg_two_ledgers_on_one_connection_to_the_settlement_ledger(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    own = uuid4()
    t = await base(session, company, user, -1200, "Hyra", own)
    seams.matches = {str(t): {"template": make_template(debit_account="5010", credit_account="1931"), "confidence": 0.9}}
    seams.topology = Topology([], {str(own): ("1930", ["1931"])})
    res = await post(client, t)
    assert any(s["debit_account"] == "5010" and s["credit_account"] == "1930" for s in suggestions(res, t))

  async def test_withholds_a_template_whose_twin_leg_sits_in_the_counter_position_settlement_against_itself(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    live = uuid4()
    t = await base(session, company, user, 217.04, "Ränta", live)
    seams.matches = {str(t): {"template": make_template(debit_account="1940", credit_account="1931"), "confidence": 0.9}}
    seams.topology = Topology([], {str(live): ("1940", ["1931"])})
    res = await post(client, t)
    # The TS asserted no `cp:` id, a prefix the ids never carry (COUNTERPARTY_PREFIX is "counterparty:"): the
    # counterpart suggestion itself is what must be absent.
    assert not any(s["source"] == "counterparty" for s in suggestions(res, t))

  async def test_keeps_a_learned_suggestion_whose_only_19xx_leg_is_the_transaction_s_own_orphaned_settlement_ledger(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    # A transaction still stranded on the orphaned 1931 row: the template learned as 5010 / 1931 is valid for it.
    orphan = uuid4()
    t = await base(session, company, user, -1200, "Hyra", orphan)
    seams.matches = {str(t): {"template": make_template(debit_account="5010", credit_account="1931"), "confidence": 0.9}}
    seams.topology = Topology(["1931"], {str(orphan): ("1931", ["1940"])})
    res = await post(client, t)
    assert res.status_code == 200
    assert any(s["debit_account"] == "5010" and s["credit_account"] == "1931" for s in suggestions(res, t))

  @behind_pin("files", "src/lib/transactions/propose.ts", "bindTemplateToSettlementAccount puts a learned bank leg on the row's own ledger")
  async def test_offers_a_template_learned_on_another_own_currency_account_on_the_transaction_s_own_ledger(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    # crm#1046: a card fee learned on the GBP ledger 1934, matched on the EUR row: the booking credits 1932, so the
    # review must show 1932.
    eur = uuid4()
    t = await base(session, company, user, -0.5, "Card fee", eur)
    seams.matches = {str(t): {"template": make_template(debit_account="6570", credit_account="1934"), "confidence": 0.9}}
    seams.topology = Topology([], {str(eur): ("1932", [])})
    rows = suggestions(await post(client, t), t)
    assert any(s["debit_account"] == "6570" and s["credit_account"] == "1932" for s in rows)
    assert not any(s["credit_account"] == "1934" for s in rows)

  async def test_keeps_an_own_account_transfer_suggestion_s_counter_ledger(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    eur = uuid4()
    t = await base(session, company, user, -200, "To GBP", eur)
    seams.matches = {str(t): {"template": make_template(debit_account="1934", credit_account="1932"), "confidence": 0.9}}
    seams.topology = Topology([], {str(eur): ("1932", [])})
    assert any(s["debit_account"] == "1934" and s["credit_account"] == "1932" for s in suggestions(await post(client, t), t))

  async def test_keeps_a_counterparty_suggestion_whose_accounts_are_clean(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t = await base(session, company, user)
    seams.matches = {str(t): {"template": make_template(debit_account="1930", credit_account="8311"), "confidence": 0.9}}
    seams.topology = Topology(["1931"])
    res = await post(client, t)
    assert res.status_code == 200
    assert any(s["debit_account"] == "1930" and s["credit_account"] == "8311" for s in suggestions(res, t))

  async def test_does_not_query_the_orphan_set_when_no_counterparty_template_references_a_19xx_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t = await base(session, company, user)
    seams.matches = {str(t): {"template": make_template(debit_account="6570", credit_account="2440"), "confidence": 0.9}}
    res = await post(client, t)
    assert res.status_code == 200
    assert seams.topology_calls == 0


PAYOUT: Any = {"journal_entry_id": "je-salary", "salary_run_id": "run-1", "voucher": "L12", "entry_date": "2026-10-25", "period": "2026-10"}


class TestSalaryRunPayouts:
  """crm#1685: an outgoing row with no text the catalog knows, as an Open Payments payout lands."""

  async def test_names_the_run_s_verifikat_for_a_row_a_booked_run_pays_out_whatever_the_row_s_text(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t = await base(session, company, user, -18500, "Okänd transaktion", uuid4())
    seams.payouts = SalaryRunPayouts(links={str(t): PAYOUT})
    res = await post(client, t)
    assert res.status_code == 200
    assert res.json()["salary_payouts"] == {str(t): PAYOUT}
    [(asked_company, [row])] = seams.payout_calls
    assert (asked_company, row["id"], row["amount"]) == (company, str(t), -18500)
    # The proposals still come: the payout is the row's match, not a booking.
    assert str(t) in res.json()["template_suggestions"]

  async def test_names_nothing_for_a_row_with_no_cash_account_the_match_names_the_bank_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t = await base(session, company, user, -18500, "Okänd transaktion")
    seams.payouts = SalaryRunPayouts(links={str(t): PAYOUT})
    res = await post(client, t)
    assert res.status_code == 200
    assert res.json()["salary_payouts"] == {}

  async def test_answers_the_proposals_when_the_salary_read_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t = await base(session, company, user, -18500, "Okänd transaktion", uuid4())
    seams.payouts = RuntimeError("salary_runs read failed")
    res = await post(client, t)
    assert res.status_code == 200
    assert res.json()["salary_payouts"] == {}
    assert str(t) in res.json()["template_suggestions"]
    assert res.json()["direct_booking"] == {"enabled": True}
