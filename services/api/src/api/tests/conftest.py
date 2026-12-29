import os

# Set environment to testing BEFORE importing any application code
# This must happen before settings are loaded
# Note: Settings uses FORTKNOX_ prefix, so we need FORTKNOX_ENV not ENV
os.environ["FORTKNOX_ENV"] = "testing"
# A placeholder tenant so the MCP server (which needs an issuer) is mounted the
# same way in CI, where no env file is present, as locally.
os.environ["FORTKNOX_AUTH0_DOMAIN"] = "fortknox-test.example.com"
# The ported entitlement gate is tested as Accounted runs it; tests/billing covers the free default (RULINGS 17).
os.environ["FORTKNOX_EVERYTHING_FREE"] = "false"
# Each xdist worker gets a Redis database of its own (as it does a Postgres one) within the run's slot of 16,
# and none uses the developer's database 0. So at most 15 workers.
os.environ["FORTKNOX_REDIS_DB"] = str(
  16 * int(os.environ.get("FORTKNOX_TEST_SLOT", "0")) + 1 + int(os.environ.get("PYTEST_XDIST_WORKER", "gw0").removeprefix("gw"))
)


from collections.abc import Iterator
from pathlib import Path

import pytest
from api.settings import settings
from api.tests.fixtures import *  # noqa: F403


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
  """A test marked needs_stub("<stub>") waits for that PortStub's owner module; wave 7 removes the markers."""
  for item in items:
    marker = item.get_closest_marker("needs_stub")
    if marker is not None:
      item.add_marker(pytest.mark.skip(reason=f"needs stub {marker.args[0] if marker.args else '?'} (PLAN 4.10)"))


@pytest.fixture(autouse=True)
def _files_in_a_temporary_folder(tmp_path: Path) -> Iterator[None]:
  """Uploaded files go to a folder of the test's own, never the developer's ./data or a bucket."""
  original = (settings.FILES_DIR, settings.STORAGE_ENDPOINT_URL)
  settings.FILES_DIR, settings.STORAGE_ENDPOINT_URL = str(tmp_path / "files"), ""
  yield
  settings.FILES_DIR, settings.STORAGE_ENDPOINT_URL = original


@pytest.fixture(autouse=True)
def _fresh_exchange_rate_state() -> Iterator[None]:
  """api.currency.riksbanken keeps a process-wide window memo and cool-off; vitest gave each file a fresh module, so
  every test here starts with an empty one."""
  from api.currency.riksbanken import reset_exchange_rate_state_for_tests

  reset_exchange_rate_state_for_tests()
  yield
  reset_exchange_rate_state_for_tests()
