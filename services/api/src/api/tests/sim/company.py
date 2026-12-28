"""The built company as the tests see it (tests/sim/company.ts): the ids the build left behind, the plan and answer key
its seed gives, and read access through the same tools a customer's agent reads with. Fails with the fix when nothing
has been built."""

import json
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID

from api.cli.closing.sim_build import DATABASE, DIRECTORY
from api.common.db.postgres import create_async_sessionmaker, json_serializer
from api.tests.fixtures.database import _url
from api.tests.sim.answer_key import AnswerKey, compute_answer_key
from api.tests.sim.build import SimState
from api.tests.sim.doors import SimDoors
from api.tests.sim.generate import SimPlan, generate_company
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

SIM_STATE_FILE = DIRECTORY / "state.json"


@dataclass(frozen=True)
class SimCompany:
  state: SimState
  plan: SimPlan
  key: AnswerKey
  # What the tests read the ledger itself through is `doors.session()`.
  doors: SimDoors


def _read_state(state_file: Path) -> SimState:
  if not state_file.exists():
    raise RuntimeError(f"no simulated company: run uv run python -m api.cli closing sim-build --reset in services/api ({state_file} is missing)")
  state = json.loads(state_file.read_text(encoding="utf-8"))
  # JSON has no integer keys.
  return SimState(**{**state, "fiscal_periods": {int(year): id_ for year, id_ in state["fiscal_periods"].items()}})


def load_sim_company(state_file: Path = SIM_STATE_FILE, database: str = DATABASE) -> SimCompany:
  state = _read_state(state_file)
  full = generate_company(state.seed, state.scale)
  # A build told to stop early is judged on the events it played.
  plan = replace(full, events=full.events[: state.events])
  # No pool: a test module loads the company once, and each of its tests has an event loop of its own.
  engine = create_async_engine(_url(database, "asyncpg"), poolclass=NullPool, json_serializer=json_serializer)
  doors = SimDoors(create_async_sessionmaker(engine), UUID(state.company_id), UUID(state.user_id))
  return SimCompany(state=state, plan=plan, key=compute_answer_key(plan), doors=doors)
