"""Build the simulated company and write what its tests need to .local/sim/state.json (scripts/sim/build.ts). See
api/tests/sim/build.py. Needs the dev dependencies and the local compose stack.

  uv run python -m api.cli closing sim-build                           # the small company
  uv run python -m api.cli closing sim-build --reset                   # into a freshly migrated database
  SIM_SCALE=full uv run python -m api.cli closing sim-build            # the nightly company
  uv run python -m api.cli closing sim-build --until 2024-06-30        # stop partway through its life

The company goes into a database of its own, fortknox_sim (Accounted's tool-pg stack), created and migrated on the first
run; SIM_SEED picks another company. Tool logs go to .local/sim/build.log and uploaded files to .local/sim/files.
SIM_POSTGRES_DB, SIM_USER_ID and SIM_PERSONNUMMER_KEY name another migrated database on this machine, the user who gets
the company and the key its API reads personnummer with, to click around in the company there.

The target must be this machine: a database elsewhere is refused.
"""

import json
import os
import secrets
import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from pathlib import Path
from uuid import UUID, uuid4

import typer

DIRECTORY = Path(".local/sim")
DATABASE = "fortknox_sim"
_THIS_MACHINE = frozenset({"127.0.0.1", "localhost"})
_SCALES = ("small", "full")


async def _prepare_database(*, reset: bool) -> None:
  """The throwaway database: a copy of the migrated template the test runs share."""
  from sqlalchemy import create_engine, text

  from api.tests.fixtures.database import _create_from_template, _url

  if not reset:
    admin = create_engine(_url("postgres", "psycopg2"))
    try:
      with admin.connect() as connection:
        if connection.execute(text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": DATABASE}).first():
          return
    finally:
      admin.dispose()
  await _create_from_template(DATABASE)


async def build(*, until: str | None, state_file: str | None, reset: bool) -> None:
  from api.settings import settings

  seed = int(os.environ.get("SIM_SEED", "20240101"))
  scale = os.environ.get("SIM_SCALE", "small")
  if scale not in _SCALES:
    raise ValueError(f"SIM_SCALE is small or full, not {scale}")
  if settings.POSTGRES_HOST not in _THIS_MACHINE:
    raise ValueError(f"refusing a database elsewhere: {settings.POSTGRES_HOST}")
  own_database = os.environ.get("SIM_POSTGRES_DB")
  own_user = os.environ.get("SIM_USER_ID")
  if bool(own_database) != bool(own_user):
    raise ValueError("SIM_POSTGRES_DB and SIM_USER_ID go together: the user must exist in that database")
  if own_database and reset:
    raise ValueError("--reset replaces the throwaway database only, never the one SIM_POSTGRES_DB names")

  DIRECTORY.mkdir(parents=True, exist_ok=True)
  console = sys.stdout
  with (DIRECTORY / "build.log").open("w", encoding="utf-8") as log, redirect_stdout(log), redirect_stderr(log):
    if not own_database:
      # Before the settings name the simulated company's database: the shared template is named after the configured one.
      await _prepare_database(reset=reset)

    # Every session of the run, one a service opens for itself included, reads these.
    settings.POSTGRES_DB = own_database or DATABASE
    settings.FILES_DIR, settings.STORAGE_ENDPOINT_URL = str(DIRECTORY / "files"), ""
    settings.SMTP_HOST = ""
    os.environ["PERSONNUMMER_ENCRYPTION_KEY"] = os.environ.get("SIM_PERSONNUMMER_KEY") or secrets.token_hex(32)

    # Imported here, with the output redirected and the settings in place: the modules may read both as they load.
    from sqlalchemy import text

    from api.common.db.postgres import create_async_engine, create_async_sessionmaker
    from api.common.init import ensure_initialized
    from api.tests.sim.answer_key import compute_answer_key
    from api.tests.sim.build import build_sim_company
    from api.tests.sim.generate import generate_company
    from api.tests.sim.network import sim_network

    def say(line: str) -> None:
      typer.echo(line, file=console)

    ensure_initialized()
    plan = generate_company(seed, "full" if scale == "full" else "small")
    key = compute_answer_key(plan)
    engine = create_async_engine(
      dsn=str(settings.get_postgres_dsn("asyncpg")), application_name="sim-build", pool_size=1, pool_recycle=settings.DATABASE_POOL_RECYCLE_SECONDS
    )
    try:
      sessions = create_async_sessionmaker(engine)
      user_id = UUID(own_user) if own_user else uuid4()
      if not own_user:
        async with sessions() as session, session.begin():
          await session.execute(
            text("INSERT INTO users (id, auth0_sub, email) VALUES (:id, :sub, :email)"),
            {"id": user_id, "sub": f"sim|{user_id}", "email": f"sim-{user_id}@example.invalid"},
          )
      say(f"Building {scale} company, seed {seed}: {len(plan.events)} events")
      with sim_network():
        state = await build_sim_company(plan, key, sessions=sessions, user_id=user_id, until=until, on_progress=say)
      if own_user:
        # The user's login lands in this company, not the one they had.
        async with sessions() as session, session.begin():
          await session.execute(
            text(
              "INSERT INTO user_preferences (user_id, active_company_id) VALUES (:u, :c)"
              + " ON CONFLICT (user_id) DO UPDATE SET active_company_id = EXCLUDED.active_company_id"
            ),
            {"u": user_id, "c": UUID(state.company_id)},
          )
    finally:
      await engine.dispose()
    Path(state_file or DIRECTORY / "state.json").write_text(f"{json.dumps(asdict(state), indent=2)}\n", encoding="utf-8")
    say(f"Built {state.events} events in {state.seconds} s: company {state.company_id}")
