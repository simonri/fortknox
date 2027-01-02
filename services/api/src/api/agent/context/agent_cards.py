"""The cards of the agent picture's agents column (port of src/lib/agent-context/agent-cards.ts): which connections stand on one card, and
which questions and proposals belong to it. What a card's line says is worked out in the browser
(apps/web/src/lib/agent-context/agent-cards.ts, the whole file).

One card per product: the connections the screen names by their kind (Claude, ChatGPT, a local client, an MCP client whose client is not
known) are one card per kind. A connection with a name of its own (a hand-made key, a partner's key) is a card of its own, and a service
account's connections are one card per account.

A question or a proposal belongs to a card when its row names one of the card's connections by id. A row that carries a label and no id
belongs to the card whose connections alone write that label; a label two cards can write belongs to neither. Pure: no IO.
"""

import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final, Protocol


class CardConnection(Protocol):
  """What a connection carries for it to be put on a card."""

  @property
  def id(self) -> str:
    """The api key's id."""
    ...

  @property
  def kind(self) -> str:
    """The ConnectionKind of apps/web/src/lib/settings/mcp-connections.ts."""
    ...

  @property
  def name(self) -> str | None:
    """A hand-made key's own name or a partner's name; None when the screen names the client by its kind."""
    ...

  @property
  def service_account(self) -> str | None:
    """The service account the connection belongs to, by its name; None for a person's connection."""
    ...

  @property
  def service_account_id(self) -> str | None: ...

  @property
  def label(self) -> str | None:
    """What the connection is called in the records it writes; None when that is not known."""
    ...


@dataclass(slots=True)
class CardOf[T: CardConnection]:
  id: str
  kind: str
  name: str | None
  service_account: str | None
  # The connections behind the card, in the order they were given.
  connections: list[T] = field(default_factory=list)
  # The labels only this card's connections write in the records.
  labels: list[str] = field(default_factory=list)


def agent_card_id(connection: CardConnection) -> str:
  """The id of the card a connection stands on: its service account, itself when it has a name of its own, otherwise its kind."""
  if connection.service_account_id:
    return f"account:{connection.service_account_id}"
  if connection.name is not None:
    return f"key:{connection.id}"
  return connection.kind


AGENT_CARD_ID_RE: Final = r"^(?:[a-z_]{1,40}|(?:account|key):[0-9A-Za-z-]{1,64})$"
"""What a card's id looks like: a kind, or `account:` or `key:` and an id. A door that is handed one checks it against this."""


def is_agent_card_id(value: str) -> bool:
  return re.fullmatch(AGENT_CARD_ID_RE, value) is not None


def agent_cards[T: CardConnection](connections: Sequence[T]) -> list[CardOf[T]]:
  """The connections as cards, in the order each card's first connection was given (the loader gives the ones that worked last first). Each
  card knows the labels it alone can have written: the ownership is worked out over every card, so it is the same however many of them a
  screen lists."""
  cards: dict[str, CardOf[T]] = {}
  writers: defaultdict[str, set[str]] = defaultdict(set)
  for connection in connections:
    card_id = agent_card_id(connection)
    if card_id not in cards:
      # A service account's card is the account: no key's name stands for it.
      name = None if connection.service_account_id else connection.name
      cards[card_id] = CardOf(card_id, connection.kind, name, connection.service_account)
    cards[card_id].connections.append(connection)
    if connection.label:
      writers[connection.label].add(card_id)
  for card in cards.values():
    own = [connection.label for connection in card.connections if connection.label and len(writers[connection.label]) == 1]
    card.labels = list(dict.fromkeys(own))
  return list(cards.values())


class StagerRef(Protocol):
  """Who a question or a proposal says staged it."""

  @property
  def actor_id(self) -> str | None: ...

  @property
  def actor_label(self) -> str | None: ...


class _HasId(Protocol):
  @property
  def id(self) -> str: ...


class OwningCard(Protocol):
  @property
  def connections(self) -> Sequence[_HasId]: ...

  @property
  def labels(self) -> Sequence[str]: ...


def card_owns_row(card: OwningCard, row: StagerRef) -> bool:
  """Whether a row belongs to a card: it names one of the card's connections by id, or it carries a label and no id, and the card alone owns
  that label. A row that names a connection by id is never read by its label."""
  if row.actor_id:
    return any(connection.id == row.actor_id for connection in card.connections)
  return bool(row.actor_label) and row.actor_label in card.labels


@dataclass(frozen=True, slots=True)
class PictureWorkCount:
  """How many questions a stager asked and how many proposals it prepared."""

  questions: int
  proposals: int


@dataclass(frozen=True, slots=True)
class PictureWork:
  """The day's questions and proposals by who staged them: under the connection's id, or its label when the row has no id."""

  by_connection: dict[str, PictureWorkCount]
  by_label: dict[str, PictureWorkCount]


def tally_work(questions: Sequence[StagerRef], proposals: Sequence[StagerRef]) -> PictureWork:
  """Questions and proposals counted by who staged them: by connection for the rows that name one, by label for the rows that carry a label
  alone. A row with neither is counted nowhere."""

  def counted(key: str) -> dict[str, PictureWorkCount]:
    def stagers(rows: Sequence[StagerRef]) -> Counter[str]:
      return Counter(stager for row in rows if (stager := row.actor_id if key == "id" else None if row.actor_id else row.actor_label))

    asked, prepared = stagers(questions), stagers(proposals)
    return {stager: PictureWorkCount(asked[stager], prepared[stager]) for stager in dict.fromkeys((*asked, *prepared))}

  return PictureWork(by_connection=counted("id"), by_label=counted("label"))


# Questions, and proposals, a card's panel lists at most; the counts carry the rest.
AGENT_WORK_SHOWN: Final = 10
# How many days back a card's approved and rejected proposals are counted.
AGENT_RESOLVED_DAYS: Final = 30
