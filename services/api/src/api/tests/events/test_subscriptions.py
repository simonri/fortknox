"""Port of src/lib/events/__tests__/subscriptions.test.ts and event-coverage.test.ts.

subscriptions.fixture.json is Accounted's characterisation of every event subscription its lib/init wires (copied
verbatim): per event type, the consumers in dispatch order. Fortknox subscribes at import time (api.events.registry and
the integration loader); these tests compare that wiring with the fixture. PENDING_CONSUMERS keeps them from being
equal yet: consumers whose handler module has not landed (its owner chunk is named). It has to shrink to nothing, and a
consumer that lands without leaving it fails the first test.
"""

import json
from pathlib import Path

import pytest
from api.events import consumer_index
from api.events.bus import event_bus, handler_name
from api.events.types import EVENT_PAYLOADS
from api.integrations.catalog import configured_extension_ids

FIXTURE: dict[str, list[str]] = json.loads((Path(__file__).parent / "subscriptions.fixture.json").read_text())

PENDING_CONSUMERS: dict[str, str] = {
  "unlearn-on-reversal": "bookkeeping.api.14",
  "accrual-origin-reversal": "bookkeeping.api.14",
  "tax-account-row-follows-correction": "skatteverket.api.07",
  "attest-notify": "purchasing.api.08",
  "inbox-bank-match": "events.api.03",
  "forecast-realise": "events.api.03",
  "inbox-receipt-follow": "events.api.03",
  "agent-feedback-relay": "events.api.03",
  "deleted-company-bank-feeds": "events.api.03",
  "suggestion-detectors": "agent.api.27",
  "ext:stripe": "webshops.api.02",
  "ext:whatsapp-inbox": "channels.api.02",
}
"""Consumers of the fixture whose handler is not ported yet, with the chunk that ports it."""


def core_event_types() -> list[str]:
  """Accounted's CoreEvent union: one payload model per type in api.events.types."""
  return sorted(EVENT_PAYLOADS)


@pytest.fixture(scope="module")
def wired() -> dict[str, list[str]]:
  """Every subscription on the process bus, as the app wires it (the registry, the integration loader), per event type
  in dispatch order: the worker-run subscriptions first, then the inline ones, as emit() runs them."""
  import api.app  # noqa: F401 (the app's wiring: the event registry and the enabled integrations)

  table: dict[str, list[str]] = {}
  for event_type in sorted(EVENT_PAYLOADS):
    names = [handler_name(handler) for handler in event_bus.handlers_for(event_type)]
    if names:
      table[event_type] = names
  return table


def expected_subscriptions() -> dict[str, list[str]]:
  """The fixture as this run should see it: an integration's consumer only when that integration is enabled, nothing of
  a pending consumer."""
  loaded = {f"ext:{extension_id}" for extension_id in configured_extension_ids()}
  expected: dict[str, list[str]] = {}
  for event_type, consumers in FIXTURE.items():
    kept = [c for c in consumers if c not in PENDING_CONSUMERS and (not c.startswith("ext:") or c in loaded)]
    if kept:
      expected[event_type] = kept
  return dict(sorted(expected.items()))


class TestEventSubscriptions:
  def test_match_the_characterised_set_each_event_type_its_consumers_in_dispatch_order(self, wired: dict[str, list[str]]) -> None:
    assert wired == expected_subscriptions()
    # A pending consumer that has landed leaves PENDING_CONSUMERS.
    assert {c for consumers in wired.values() for c in consumers} & set(PENDING_CONSUMERS) == set()

  def test_are_exactly_the_consumers_the_index_declares(self) -> None:
    # The consumer index the bus reads (api.events.consumer_index) is the fixture, kept by hand beside it.
    assert {event_type: list(consumers) for event_type, consumers in consumer_index.EVENT_CONSUMER_INDEX.items()} == FIXTURE

  def test_each_subscription_is_a_declared_consumer_of_its_event_type(self, wired: dict[str, list[str]]) -> None:
    undeclared = [(event_type, c) for event_type, consumers in wired.items() for c in consumers if not consumer_index.is_indexed_consumer(event_type, c)]
    assert undeclared == [], "a subscription that is not a declared consumer: name it after its consumer (on(..., consumer_id=...))"
    for event_type, consumers in wired.items():
      assert len(set(consumers)) == len(consumers), f"{event_type} has a consumer twice"


# ── Event type coverage (event-coverage.test.ts) ─────────────────────────────────────────────────────────────────

UNCONSUMED: tuple[str, ...] = (
  # Draft lifecycle: drafted is always followed by journal_entry.committed; cancelled and deleted concern entries
  # without a voucher number.
  "journal_entry.drafted",
  "journal_entry.cancelled",
  "journal_entry.deleted",
  # Master data and company lifecycle.
  "account.deleted",
  "article.created",
  "article.updated",
  # Annual report filing (Bolagsverket).
  "arsredovisning.forelagd",
  "arsredovisning.registered",
  "arsredovisning.status_changed",
  "arsredovisning.uploaded",
  # Collections (inkasso) case lifecycle.
  "collection.case_opened",
  "collection.case_updated",
  "collection.case_closed",
  # Invoicing and payroll.
  "recurring_invoice.executed",
  "salary_run.approval_reverted",
  # Skattekonto sync.
  "skattekonto.synced",
  "skattekonto.balance.changed",
  "skattekonto.transaction.upcoming",
  "skattekonto.connection.expired",
  # Connection lifecycle of Stripe and the sales channels (a till or webshop connected wakes a suggestion detector;
  # these wake nothing).
  "stripe.connected",
  "stripe.disconnected",
  "shopify.disconnected",
  "woocommerce.disconnected",
  "zettle.disconnected",
)
"""Emitted, but neither persisted nor consumed today. Adding a consumer (or persisting one) means taking it off."""


def _consumed(event_type: str) -> bool:
  return len(FIXTURE.get(event_type, [])) > 0


class TestEventTypeCoverage:
  def test_reads_every_event_type_of_the_core_event_union(self) -> None:
    types = core_event_types()
    assert types
    assert len(set(types)) == len(types)
    assert [t for t in FIXTURE if t not in types] == [], "subscribed event types missing from the union"

  def test_gives_every_event_type_a_decision_persisted_consumed_or_unconsumed(self) -> None:
    undecided = [t for t in core_event_types() if not _consumed(t) and t not in UNCONSUMED]
    assert undecided == [], "a new event type needs a decision: persist it (event-log), consume it, or list it in UNCONSUMED with a reason"

  def test_lists_in_unconsumed_only_event_types_that_exist_and_that_nothing_persists_or_consumes(self) -> None:
    types = core_event_types()
    stale = [t for t in UNCONSUMED if t not in types or _consumed(t)]
    assert stale == [], "take these off UNCONSUMED: they are gone or have a consumer now"
    assert len(set(UNCONSUMED)) == len(UNCONSUMED)
