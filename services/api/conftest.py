"""Gives this test run a slot of its own, so test runs in other checkouts (git worktrees) can't touch its databases.

Each slot has its own Postgres databases and its own block of 16 Redis databases. The slot is held with a file
lock for the whole run and handed to the xdist workers through the environment. Redis normally has 16 databases,
which makes one slot: test runs then take turns. Start Redis with more (the compose file asks
for 128) and up to FORTKNOX_TEST_SLOTS (default 2) run side by side.

Memory, not Redis, is the real limit: every xdist worker is a Python process of ~300 MB plus its own Postgres
database, and eight runs of eight workers each (several port agents testing at once) ran a 32 GB machine out of
memory. So `-n auto` means FORTKNOX_TEST_WORKERS workers (default 4), not one per CPU, a higher `-n` is lowered to
that (an agent's `-n 14` once took 10 GB), and at most
FORTKNOX_TEST_SLOTS runs share the machine. Those caps can't see other work on the machine (another project's tests, a
browser), so a run also waits, up to MEMORY_WAIT_SECONDS, until FORTKNOX_TEST_MIN_FREE_MB (default 6000) is available.
"""

import fcntl
import os
import sys
import time
from pathlib import Path
from typing import IO

import pytest

SLOT_ENV = "FORTKNOX_TEST_SLOT"
REDIS_DATABASES_PER_SLOT = 16
MAX_SLOTS = 8
SLOTS = max(1, min(MAX_SLOTS, int(os.environ.get("FORTKNOX_TEST_SLOTS", "2"))))
AUTO_WORKERS = max(1, int(os.environ.get("FORTKNOX_TEST_WORKERS", "4")))
MIN_FREE_MB = int(os.environ.get("FORTKNOX_TEST_MIN_FREE_MB", "0" if os.environ.get("CI") else "6000"))
MEMORY_WAIT_SECONDS = 600
LOCK_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "fortknox" / "test-slots"

_held: IO[str] | None = None


def _redis_databases() -> int:
  try:
    import redis

    client = redis.Redis(
      host=os.environ.get("FORTKNOX_REDIS_HOST", "127.0.0.1"),
      port=int(os.environ.get("FORTKNOX_REDIS_PORT", "6389")),
      socket_connect_timeout=1,
    )
    return int(client.config_get("databases")["databases"])
  except Exception:
    return REDIS_DATABASES_PER_SLOT


def _available_mb() -> int | None:
  """MemAvailable, or None where /proc/meminfo doesn't exist (macOS)."""
  try:
    lines = Path("/proc/meminfo").read_text().splitlines()
  except OSError:
    return None
  return next((int(line.split()[1]) // 1024 for line in lines if line.startswith("MemAvailable:")), None)


def _wait_for_memory() -> None:
  """Called with the slot held, so waiting runs queue up. Goes ahead after the limit: a slow run beats a stuck one."""
  deadline = time.monotonic() + MEMORY_WAIT_SECONDS
  waiting = False
  while (free := _available_mb()) is not None and free < MIN_FREE_MB and time.monotonic() < deadline:
    if not waiting:
      print(f"Waiting for memory: {free} MB available, a test run wants {MIN_FREE_MB} MB.", file=sys.stderr)
      waiting = True
    time.sleep(5)


def _take_slot() -> int:
  global _held
  slots = max(1, min(SLOTS, _redis_databases() // REDIS_DATABASES_PER_SLOT))
  LOCK_DIR.mkdir(parents=True, exist_ok=True)
  waiting = False
  while True:
    for slot in range(slots):
      handle = (LOCK_DIR / f"{slot}.lock").open("w")
      try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
      except BlockingIOError:
        handle.close()
        continue
      handle.write(f"{os.getpid()} {Path.cwd()}\n")
      handle.flush()
      _held = handle
      return slot
    if not waiting:
      print(f"Waiting for a test slot: other test runs hold all {slots}.", file=sys.stderr)
      waiting = True
    time.sleep(1)


# xdist workers inherit the slot their controller took.
if "PYTEST_XDIST_WORKER" not in os.environ and SLOT_ENV not in os.environ:
  os.environ[SLOT_ENV] = str(_take_slot())
  _wait_for_memory()


def pytest_xdist_auto_num_workers(config: object) -> int:
  return AUTO_WORKERS


@pytest.hookimpl(tryfirst=True)
def pytest_cmdline_main(config: pytest.Config) -> None:
  """Runs before xdist's own hook, which turns numprocesses into workers."""
  asked = getattr(config.option, "numprocesses", None)
  if isinstance(asked, int) and asked > AUTO_WORKERS:
    print(f"-n {asked} lowered to {AUTO_WORKERS} (FORTKNOX_TEST_WORKERS).", file=sys.stderr)
    config.option.numprocesses = AUTO_WORKERS


SHARD_ENV = "FORTKNOX_TEST_SHARD"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
  """FORTKNOX_TEST_SHARD=k/n keeps the k-th of n shares of the test files (CI runs the shares as parallel jobs).

  Whole files go to one shard, so module fixtures are built once. Files are handed out largest first to the
  shard with the fewest tests so far, which keeps the shards near equal; the split depends only on what was
  collected, so every xdist worker and every CI job computes the same one."""
  spec = os.environ.get(SHARD_ENV)
  if not spec:
    return
  index, count = (int(part) for part in spec.split("/"))
  if not 1 <= index <= count:
    raise pytest.UsageError(f"{SHARD_ENV}={spec}: want k/n with 1 <= k <= n")
  sizes: dict[str, int] = {}
  for item in items:
    sizes[item.nodeid.split("::")[0]] = sizes.get(item.nodeid.split("::")[0], 0) + 1
  loads = [0] * count
  owner: dict[str, int] = {}
  for path in sorted(sizes, key=lambda p: (-sizes[p], p)):
    shard = loads.index(min(loads))
    owner[path] = shard
    loads[shard] += sizes[path]
  keep = [item for item in items if owner[item.nodeid.split("::")[0]] == index - 1]
  dropped = [item for item in items if owner[item.nodeid.split("::")[0]] != index - 1]
  if dropped:
    config.hook.pytest_deselected(items=dropped)
    items[:] = keep
