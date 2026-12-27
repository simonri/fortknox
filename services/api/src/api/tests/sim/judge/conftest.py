"""Reports judged against the simulated company: reads a company `api.cli closing sim-build` put in its database, never
writes (the `sim` project of Accounted's vitest.config.ts). Only collected with SIM_TESTS set: `uv run task test_sim`."""

import os
from collections.abc import Iterator

import pytest
from api.tests.sim.setup import sim_setup

collect_ignore_glob = [] if os.environ.get("SIM_TESTS") else ["test_*.py"]


@pytest.fixture(autouse=True)
def _over_the_simulated_company() -> Iterator[None]:
  with sim_setup():
    yield
