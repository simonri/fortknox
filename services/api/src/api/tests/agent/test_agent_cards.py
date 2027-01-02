"""The cases of src/lib/agent-context/__tests__/agent-cards.test.ts over what the API has of agent-cards.ts: which connections share a card and
which rows belong to it. The whole suite runs over the browser's copy (apps/web/src/lib/agent-context/agent-cards.test.ts)."""

from dataclasses import dataclass, replace

import pytest
from api.agent.context.agent_cards import CardOf, PictureWork, PictureWorkCount, agent_card_id, agent_cards, card_owns_row, is_agent_card_id, tally_work


@dataclass(frozen=True)
class Connection:
  id: str
  kind: str = "claude"
  name: str | None = None
  service_account: str | None = None
  service_account_id: str | None = None
  label: str | None = "Claude (Anthropic)"


@dataclass(frozen=True)
class Row:
  actor_id: str | None
  actor_label: str | None


def key(id_: str, name: str) -> Connection:
  return Connection(id_, kind="key", name=name, label=name)


def account(id_: str, account_id: str, name: str) -> Connection:
  return Connection(id_, kind="key", name=f"nyckel {id_}", service_account=name, service_account_id=account_id, label=name)


class TestAgentCardId:
  def test_names_a_card_by_its_kind_its_named_connection_or_its_service_account(self) -> None:
    assert agent_card_id(Connection("a")) == "claude"
    assert agent_card_id(Connection("b", kind="mcp")) == "mcp"
    assert agent_card_id(key("c", "Nattjobbet")) == "key:c"
    assert agent_card_id(Connection("d", kind="partner", name="Byrån")) == "key:d"
    # A partner whose name is not known is named by its kind, like any client the screen names that way.
    assert agent_card_id(Connection("e", kind="partner")) == "partner"
    # The account wins over the key's own name.
    assert agent_card_id(account("f", "sa-1", "Lönesystemet")) == "account:sa-1"

  def test_a_doors_card_id_is_a_kind_or_an_account_or_key_with_an_id(self) -> None:
    assert all(map(is_agent_card_id, ["claude", "cursor_deeplink", "key:0d6f6f0e-0000-4000-8000-000000000001", "account:sa-1"]))
    assert not any(map(is_agent_card_id, ["", "Claude", "key:", "other:x", "claude\n", "a" * 41]))


class TestAgentCards:
  def test_one_card_per_kind_in_the_order_they_came_in(self) -> None:
    local = Connection("l1", kind="local", label="MCP-klient (OAuth)")
    chatgpt = Connection("g1", kind="chatgpt", label="ChatGPT (OpenAI)")
    cards = agent_cards([Connection("c2"), local, Connection("c1"), chatgpt, Connection("c3")])
    assert [(card.id, card.kind, card.name, [c.id for c in card.connections]) for card in cards] == [
      ("claude", "claude", None, ["c2", "c1", "c3"]),
      ("local", "local", None, ["l1"]),
      ("chatgpt", "chatgpt", None, ["g1"]),
    ]

  def test_a_named_key_and_a_named_partner_key_are_cards_of_their_own_even_under_one_name(self) -> None:
    cards = agent_cards([key("k1", "Nattjobbet"), key("k2", "Nattjobbet"), Connection("p1", kind="partner", name="Byrån", label="Byrån")])
    assert [(card.id, card.name, len(card.connections)) for card in cards] == [
      ("key:k1", "Nattjobbet", 1),
      ("key:k2", "Nattjobbet", 1),
      ("key:p1", "Byrån", 1),
    ]

  def test_a_service_accounts_connections_are_one_card_per_account_named_by_the_account_alone(self) -> None:
    cards = agent_cards([account("k1", "sa-1", "Lönesystemet"), account("k2", "sa-2", "Kassan"), account("k3", "sa-1", "Lönesystemet")])
    assert [(card.id, card.kind, card.name, card.service_account, [c.id for c in card.connections]) for card in cards] == [
      ("account:sa-1", "key", None, "Lönesystemet", ["k1", "k3"]),
      ("account:sa-2", "key", None, "Kassan", ["k2"]),
    ]

  def test_a_card_has_the_labels_its_connections_alone_can_have_written(self) -> None:
    unknown = replace(Connection("m1", kind="mcp"), label=None)
    cards = agent_cards([Connection("c1"), Connection("c2"), key("k1", "Nattjobbet"), key("k2", "Nattjobbet"), key("k3", "Rapporter"), unknown])
    assert [(card.id, card.labels) for card in cards] == [
      # Two connections of one card writing one label: the card owns it, once.
      ("claude", ["Claude (Anthropic)"]),
      # Two cards can have written "Nattjobbet": neither owns it.
      ("key:k1", []),
      ("key:k2", []),
      ("key:k3", ["Rapporter"]),
      # A connection whose label is not known owns none.
      ("mcp", []),
    ]

  def test_no_cards_for_no_connections(self) -> None:
    assert agent_cards([]) == []


@pytest.fixture
def cards() -> list[CardOf[Connection]]:
  """claude, key:k1, key:k2 and key:k3."""
  return agent_cards([Connection("c1"), Connection("c2"), key("k1", "Nattjobbet"), key("k2", "Nattjobbet"), key("k3", "Rapporter")])


class TestWhichRowsBelongToACard:
  def test_a_row_that_names_one_of_its_connections_by_id(self, cards: list[CardOf[Connection]]) -> None:
    claude, night, *_ = cards
    assert card_owns_row(claude, Row("c2", None))
    assert not card_owns_row(claude, Row("k1", "Claude (Anthropic)"))
    assert card_owns_row(night, Row("k1", "Nattjobbet"))

  def test_a_row_that_carries_only_a_label_when_the_card_alone_owns_it(self, cards: list[CardOf[Connection]]) -> None:
    claude, _, _, reports = cards
    assert card_owns_row(claude, Row(None, "Claude (Anthropic)"))
    assert card_owns_row(reports, Row(None, "Rapporter"))
    assert not card_owns_row(reports, Row(None, "Claude (Anthropic)"))

  def test_a_label_two_cards_share_belongs_to_neither(self, cards: list[CardOf[Connection]]) -> None:
    assert not any(card_owns_row(card, Row(None, "Nattjobbet")) for card in cards)

  def test_a_row_that_names_a_connection_is_never_read_by_its_label_and_one_that_names_nobody_is_no_ones(self, cards: list[CardOf[Connection]]) -> None:
    # The id names a connection no card has (one that was disconnected): the label is not a second chance.
    assert not card_owns_row(cards[0], Row("gone", "Claude (Anthropic)"))
    assert not card_owns_row(cards[0], Row(None, None))
    assert not card_owns_row(cards[0], Row("", ""))


def test_work_is_counted_under_the_connection_a_row_names_or_its_label_when_it_names_none() -> None:
  work = tally_work(
    [Row("c1", "Claude (Anthropic)"), Row(None, "Rapporter"), Row(None, None)],
    [Row("c1", "Claude (Anthropic)"), Row("c2", "Claude (Anthropic)"), Row("k1", "Nattjobbet"), Row(None, "Nattjobbet"), Row(None, "Claude (Anthropic)")],
  )
  assert work == PictureWork(
    by_connection={"c1": PictureWorkCount(1, 1), "c2": PictureWorkCount(0, 1), "k1": PictureWorkCount(0, 1)},
    by_label={"Rapporter": PictureWorkCount(1, 0), "Nattjobbet": PictureWorkCount(0, 1), "Claude (Anthropic)": PictureWorkCount(0, 1)},
  )
