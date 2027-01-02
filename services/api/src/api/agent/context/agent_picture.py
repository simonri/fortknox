"""src/lib/agent-context/agent-picture.ts: the picture of what a connected agent gets. `load_agent_activity` and `load_agent_picture` are stubs
(PLAN 4.10) until agent.api.15 part 2, which ports the file."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.context.agent_cards import PictureWork
from api.common.port_stub import PortStub


@dataclass(frozen=True, slots=True)
class PictureActorActivity:
  calls_today: int
  last_call_at: str | None


@dataclass(frozen=True, slots=True)
class PictureActivity:
  """What the agents did, from the tool call log: counts and times, never which records were read."""

  now: str
  # The Stockholm calendar day the counts cover.
  day: str
  # Per connection (api key id). A connection with no row here made no call the read reached.
  actors: dict[str, PictureActorActivity]
  # True when the day held more calls than were read: the counts are then lower bounds.
  capped: bool
  # The facts an agent is given right now; None when the count could not be read.
  memory_facts: int | None
  # None when the questions and proposals could not be read.
  work: PictureWork | None


async def load_agent_activity(session: AsyncSession, company_id: UUID, now: datetime | None = None) -> PictureActivity:
  """loadAgentActivity: what the company's connections did today, and the facts it remembers now. Raises when the log cannot be read."""
  raise PortStub("src/lib/agent-context/agent-picture.ts:loadAgentActivity")


class PictureSkatteverket(TypedDict):
  state: str
  last_sync_at: str | None


class PictureWaiting(TypedDict):
  questions: int
  proposals: int


class LedgerRead(Protocol):
  async def __call__[T](self, read: Callable[[], Awaitable[T]], /) -> T: ...


@dataclass(frozen=True, slots=True)
class AgentPicturePorts:
  """What the door wires in. The loader reads the ledger and the registers only through their own readers; these belong to other modules, so the
  route hands them over. One left out leaves its part unknown, and a cash register not offered."""

  # Runs a ledger read the way the door's other ledger reads run (behind the SIE import lease).
  ledger_read: LedgerRead | None = None
  # The company's Skatteverket connection and when the skattekonto saldo was last fetched.
  skatteverket: Callable[[], Awaitable[PictureSkatteverket]] | None = None
  # What waits on the company's people, from the counters Hem and the menu read.
  waiting: Callable[[], Awaitable[PictureWaiting]] | None = None
  # Whether the installation has a cash register connector.
  pos_connector: Callable[[], bool] | None = None


async def load_agent_picture(session: AsyncSession, company_id: UUID, user_id: UUID, ports: AgentPicturePorts) -> dict[str, Any]:
  """loadAgentPicture: the AgentPicture as its JSON (keys as in the TS). Each part is best effort: a part that could not be read is None."""
  raise PortStub("src/lib/agent-context/agent-picture.ts:loadAgentPicture")
