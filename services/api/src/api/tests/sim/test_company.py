"""What the judge reads the built company through: company.py and setup.py."""

import asyncio
import json
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from api.cli.closing.sim_build import DATABASE
from api.settings import settings
from api.tests.fixtures.scratch import scratch_database
from api.tests.sim.answer_key import compute_answer_key
from api.tests.sim.build import SimState
from api.tests.sim.company import load_sim_company
from api.tests.sim.generate import generate_company
from api.tests.sim.setup import sim_setup
from sqlalchemy import text

STATE = SimState(
  seed=20240101,
  scale="small",
  company_id=str(uuid4()),
  user_id=str(uuid4()),
  fiscal_periods={2024: "period-2024"},
  salary_runs={"2024-01": "run-1"},
  events=40,
  until="2024-02-15",
  seconds=3,
)


@pytest.fixture
def state_file(tmp_path: Path) -> Path:
  """As sim-build writes it."""
  file = tmp_path / "state.json"
  file.write_text(json.dumps(asdict(STATE)), encoding="utf-8")
  return file


class TestLoadSimCompany:
  def test_says_how_to_build_a_company_when_there_is_none(self, tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match=r"no simulated company: run .*api\.cli closing sim-build.*state\.json is missing"):
      load_sim_company(tmp_path / "state.json")

  def test_judges_a_build_that_stopped_early_on_the_events_it_played(self, state_file: Path) -> None:
    company = load_sim_company(state_file)
    full = generate_company(20240101, "small")
    assert company.state == STATE
    assert company.plan.events == full.events[:40]
    assert len(full.events) > 40
    assert company.key == compute_answer_key(company.plan)
    assert company.key != compute_answer_key(full)
    assert (company.doors.company_id, company.doors.user_id) == (UUID(STATE.company_id), UUID(STATE.user_id))


@pytest.fixture(scope="module")
def database(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "sim_company") as url:
    yield url.rsplit("/", 1)[1]


def test_a_company_loaded_once_is_read_on_every_tests_own_event_loop(state_file: Path, database: str) -> None:
  doors = load_sim_company(state_file, database).doors

  async def current_database() -> str:
    async with doors.session() as session:
      return str(await session.scalar(text("SELECT current_database()")))

  assert [asyncio.run(current_database()), asyncio.run(current_database())] == [database, database]


class TestSimSetup:
  def test_reads_the_built_company_and_nothing_outside_this_machine(self) -> None:
    before = (settings.POSTGRES_DB, settings.FILES_DIR)
    with sim_setup():
      assert settings.get_postgres_dsn("asyncpg").endswith(f"/{DATABASE}")
      assert (settings.FILES_DIR, settings.STORAGE_ENDPOINT_URL) == (".local/sim/files", "")
      with pytest.raises(httpx.ConnectError, match="no network outside this machine"), httpx.Client() as client:
        client.get("https://example.com/")
    assert (settings.POSTGRES_DB, settings.FILES_DIR) == before
