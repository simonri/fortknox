"""Setup for the tests over the simulated company (tests/sim/setup.ts). The company must already be built; a test against
nothing would prove nothing."""

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from api.cli.closing.sim_build import DATABASE, DIRECTORY
from api.common.init import ensure_initialized
from api.settings import settings
from api.tests.sim.network import sim_network


@contextmanager
def sim_setup() -> Iterator[None]:
  """No network, and every session or file a service opens for itself is the built company's."""
  ensure_initialized()
  with pytest.MonkeyPatch.context() as patch, sim_network():
    patch.setattr(settings, "POSTGRES_DB", DATABASE)
    patch.setattr(settings, "FILES_DIR", str(DIRECTORY / "files"))
    patch.setattr(settings, "STORAGE_ENDPOINT_URL", "")
    yield
