"""Ports of src/lib/composition/__tests__/assistant-reads.test.ts (2), open-invoices.test.ts (4), ingest-feeds.test.ts
(2), ingest-matchers.test.ts (2) and clearing-proposals.test.ts (2). deposit-split-booking.ts has no test.

The plug-ins here are the owners' objects themselves (bankAssistantReads, bankOpenInvoices, the matchers, the feed, the
till's proposer), typed stubs in the owners' packages until they land: their metadata is checked here, against the TS's
expected values. The cases that read through an object to the helpers it wraps (the TS mocked those helpers) wait for
the owner; they name the helpers by the owners' expected Python names.
"""

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from api.common.composition.assistant_reads import ASSISTANT_READS
from api.common.composition.clearing_proposals import CLEARING_PROPOSERS
from api.common.composition.ingest_feeds import INGEST_FEEDS
from api.common.composition.ingest_matchers import INGEST_MATCHERS
from api.common.composition.open_invoices import OPEN_INVOICES
from api.companies.modules_manifest import MODULE_IDS
from api.tests.platform.composition_helpers import is_frozen
from api.transactions.ingest_feed import IngestFeed

SESSION: Any = object()


@pytest.mark.asyncio
class TestAssistantReads:
  async def test_is_frozen(self) -> None:
    assert is_frozen(ASSISTANT_READS)

  @pytest.mark.needs_stub("api.agent.bank_reads.BANK_ASSISTANT_READS")
  async def test_loads_judges_and_turns_a_read_into_a_proposal_with_the_read_helpers(self, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.agent import service as read

    reads: dict[str, Any] = {}
    proposal = {"source": "assistant"}
    load = AsyncMock(return_value=reads)
    fresh = Mock(return_value=True)
    suggest = Mock(return_value=proposal)
    monkeypatch.setattr(read, "load_reads", load)
    monkeypatch.setattr(read, "read_is_fresh", fresh)
    monkeypatch.setattr(read, "assistant_suggestion_from_read", suggest)
    row = {"transaction_id": "tx-1"}
    tx = {"id": "tx-1"}

    assert await ASSISTANT_READS.load(SESSION, "company-1", ["tx-1"]) is reads
    load.assert_awaited_once_with(SESSION, "company-1", ["tx-1"])
    assert ASSISTANT_READS.is_fresh(row, tx) is True
    fresh.assert_called_once_with(row, tx)
    assert ASSISTANT_READS.proposal(row, tx, "aktiebolag") is proposal
    suggest.assert_called_once_with(row, tx, "aktiebolag")


@pytest.mark.asyncio
class TestOpenInvoices:
  async def test_is_frozen(self) -> None:
    assert is_frozen(OPEN_INVOICES)

  @pytest.mark.needs_stub("api.invoices.bank_open_invoices.BANK_OPEN_INVOICES")
  async def test_reads_the_customer_invoice_pool_with_load_invoice_match_pool(self, monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    invoice_matching = importlib.import_module("api.invoices.invoice_matching")  # invoicing's port of invoice-matching.ts
    pool: dict[str, Any] = {"invoices": []}
    load = AsyncMock(return_value=pool)
    monkeypatch.setattr(invoice_matching, "load_invoice_match_pool", load)
    assert await OPEN_INVOICES.load_customer_invoice_pool(SESSION, "company-1") is pool
    load.assert_awaited_once_with(SESSION, "company-1")

  @pytest.mark.needs_stub("api.invoices.bank_open_invoices.BANK_OPEN_INVOICES")
  async def test_suggests_split_parts_with_suggest_part_invoices(self, monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    part_invoice_suggestions = importlib.import_module("api.invoices.part_invoice_suggestions")  # part-invoice-suggestions.ts
    suggestions = [{"seq": 1, "suggested_invoice_id": None, "suggested_supplier_invoice_id": None, "suggestion_reason": None}]
    suggest = Mock(return_value=suggestions)
    monkeypatch.setattr(part_invoice_suggestions, "suggest_part_invoices", suggest)
    entry = {"parent_amount": 1, "parts": [], "customer_invoices": [], "supplier_invoices": []}
    assert OPEN_INVOICES.suggest_split_parts(entry) is suggestions
    suggest.assert_called_once_with(entry)

  @pytest.mark.needs_stub("api.invoices.bank_open_invoices.BANK_OPEN_INVOICES")
  async def test_answers_the_categorize_intercept_with_find_invoice_match_suggestion(self, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.transactions import invoice_match_suggestion

    refusal = {"code": "TX_CATEGORIZE_SUGGEST_CI_MATCH", "details": {"candidates": []}}
    find = AsyncMock(return_value=refusal)
    monkeypatch.setattr(invoice_match_suggestion, "find_invoice_match_suggestion", find)
    log = Mock()
    entry = {"transaction": {"date": "2026-05-12", "amount": 100, "currency": "SEK"}, "debit_account": "1930", "credit_account": "1510", "is_business": True}
    assert await OPEN_INVOICES.find_categorize_interception(SESSION, "company-1", entry, log) is refusal
    find.assert_awaited_once_with(SESSION, "company-1", entry, log)


class TestIngestFeeds:
  def test_names_open_payments_owned_by_the_bank_feed_as_the_one_feed_that_rereads_and_splits(self) -> None:
    assert INGEST_FEEDS == (IngestFeed(import_source="open_payments", module="bank-feed", rereads_stored_rows=True, carries_splits=True),)
    assert is_frozen(INGEST_FEEDS)
    for feed in INGEST_FEEDS:
      assert feed.module in MODULE_IDS

  @pytest.mark.needs_stub("api.transactions.ingest_feed.IngestFeed")
  def test_answers_by_import_source_and_no_for_every_source_the_list_does_not_name(self) -> None:
    from api.transactions import ingest_feed

    asks: list[Any] = [getattr(ingest_feed, "feed_rereads_stored_rows"), getattr(ingest_feed, "feed_carries_splits")]  # noqa: B009 (banking.api.18 adds them)
    for ask in asks:
      assert ask(INGEST_FEEDS, "open_payments") is True
      for other in ("enable_banking", "camt053", "csv_seb", "manual", "mcp", None):
        assert ask(INGEST_FEEDS, other) is False


class TestIngestMatchers:
  def test_runs_the_passes_in_the_order_ingest_ran_them_each_owned_by_its_block(self) -> None:
    assert [
      {
        "order": m.order,
        "id": m.id,
        "module": m.module,
        "direction": m.direction,
        "on_reread": m.on_reread,
        "prepare": callable(m.prepare),
        "finish": callable(m.finish),
      }
      for m in INGEST_MATCHERS
    ] == [
      # prepare: the company's auto-book switch, read lazily (crm#2226).
      {"order": 300, "id": "customer-invoice", "module": "invoicing", "direction": "income", "on_reread": True, "prepare": True, "finish": False},
      {"order": 310, "id": "payment-order", "module": "payments", "direction": "expense", "on_reread": True, "prepare": True, "finish": False},
      {"order": 320, "id": "supplier-invoice", "module": "supplier-invoices", "direction": "expense", "on_reread": True, "prepare": False, "finish": False},
      {"order": 330, "id": "rot-rut-payout", "module": "invoicing", "direction": "income", "on_reread": False, "prepare": True, "finish": False},
      {"order": 340, "id": "rot-rut-payout-set", "module": "invoicing", "direction": "income", "on_reread": False, "prepare": True, "finish": False},
      {"order": 900, "id": "collections-sweep", "module": "collections", "direction": "income", "on_reread": False, "prepare": False, "finish": True},
    ]

  def test_is_written_in_its_run_order_with_unique_ids_and_orders_and_known_modules(self) -> None:
    orders = [m.order for m in INGEST_MATCHERS]
    assert orders == sorted(orders)
    assert len(set(orders)) == len(orders)
    assert len({m.id for m in INGEST_MATCHERS}) == len(INGEST_MATCHERS)
    for m in INGEST_MATCHERS:
      assert m.module in MODULE_IDS
    assert is_frozen(INGEST_MATCHERS)


class TestClearingProposers:
  def test_asks_the_till_owned_by_its_block(self) -> None:
    assert [{"id": p.id, "module": p.module} for p in CLEARING_PROPOSERS] == [{"id": "pos-payouts", "module": "pos"}]

  def test_is_frozen_with_unique_ids_and_known_modules(self) -> None:
    assert is_frozen(CLEARING_PROPOSERS)
    assert len({p.id for p in CLEARING_PROPOSERS}) == len(CLEARING_PROPOSERS)
    for p in CLEARING_PROPOSERS:
      assert p.module in MODULE_IDS
