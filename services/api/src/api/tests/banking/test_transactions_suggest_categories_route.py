"""Port of src/app/api/transactions/suggest-categories/__tests__/route.test.ts (8): POST
/transactions/suggest-categories.

Counterparty suggestions whose learned accounts reference an ORPHANED cash-account ledger are withheld (issue #1643
problem 4); a twin of the transaction's own row is rewritten to its settlement ledger. The TS mocked
findCounterpartyTemplatesBatch and loadCounterLegTopology (replaced the same way here, recording their calls) and
queued the transactions, mapping_rules and company_settings answers, which are database rows here. agent's loadReads
runs as its TS body (no stored read exists).
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import counterparty_templates
from api.cash_accounts import service as cash_accounts
from api.cash_accounts.service import CounterLegContext
from api.models.user import User
from api.tests.banking.categorize_fakes import set_settings
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.ledger.conftest import anonymous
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


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Seams:
  s = Seams()

  async def batch(session: Any, company_id: Any, transactions: Any) -> dict[str, Any]:
    return s.matches

  async def topology(session: Any, company_id: Any) -> Any:
    s.topology_calls += 1
    return s.topology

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
