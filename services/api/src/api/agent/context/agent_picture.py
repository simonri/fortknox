"""src/lib/agent-context/agent-picture.ts: the picture of what a connected agent gets. `load_agent_activity` is a stub
(PLAN 4.10) until agent.api.15, which ports the file."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


@dataclass(frozen=True, slots=True)
class PictureActorActivity:
  calls_today: int
  last_call_at: str | None


@dataclass(frozen=True, slots=True)
class PictureWorkCount:
  questions: int
  proposals: int


@dataclass(frozen=True, slots=True)
class PictureWork:
  """The day's questions and proposals by who staged them: under the connection's id, or its label when the row has no id."""

  by_connection: dict[str, PictureWorkCount]
  by_label: dict[str, PictureWorkCount]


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
