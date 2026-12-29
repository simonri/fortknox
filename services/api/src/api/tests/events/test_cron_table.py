"""The cron table (PLAN 4.5, task 0.6): every scheduled job of Accounted (docs/port/manifest/crons.csv) has exactly one
Fortknox actor on its schedule, either the ported actor or a placeholder that raises PortStub until its module lands."""

import csv
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from api import jobs as _jobs  # noqa: F401 (declares every actor, as the worker and the scheduler do)
from api.common.port_stub import PortStub
from api.tests.port_manifest import pending_repin
from api.worker import cron_placeholders, scheduler_middleware
from api.worker.cron_placeholders import CRON_PLACEHOLDERS, crontab_trigger

MANIFEST = Path(__file__).resolve().parents[6] / "docs/port/manifest"


def _manifest(name: str) -> list[dict[str, str]]:
  path = MANIFEST / name
  if not path.exists():
    pytest.skip("needs the port manifest (docs/port)")
  with path.open() as fh:
    return list(csv.DictReader(fh))


def _scheduled() -> dict[str, list[Any]]:
  by_name: dict[str, list[Any]] = {}
  for func, trigger in scheduler_middleware.cron_triggers:
    by_name.setdefault(func.__self__.actor_name, []).append(trigger)
  return by_name


def _actor_for(row: dict[str, str]) -> str:
  if row["status"] == "replaced":
    match = re.match(r"actor ([\w.]+),", row["notes"])
    assert match, row
    return match.group(1)
  [placeholder] = [p for p in CRON_PLACEHOLDERS if p.path == row["path"]]
  return placeholder.actor_name


def test_every_manifest_cron_has_exactly_one_actor_on_its_schedule_in_utc() -> None:
  # A cron the last re-pin added (or rescheduled) gets its actor in its events delta chunk.
  pending = pending_repin("crons")
  rows = [r for r in _manifest("crons.csv") if r["path"] not in pending and r["status"] != "dropped"]
  assert rows
  scheduled = _scheduled()
  for row in rows:
    triggers = scheduled.get(_actor_for(row), [])
    assert len(triggers) == 1, row["path"]
    assert str(triggers[0]) == str(crontab_trigger(row["schedule"])), row["path"]
    assert str(triggers[0].timezone) == "UTC"


def test_no_actor_is_scheduled_twice() -> None:
  # An owner that adds its real actor without deleting the placeholder row would schedule the job twice.
  assert all(len(t) == 1 for t in _scheduled().values()), {k: len(v) for k, v in _scheduled().items() if len(v) > 1}
  names = [p.actor_name for p in CRON_PLACEHOLDERS]
  assert len(names) == len(set(names))


def test_placeholders_cover_exactly_the_crons_not_yet_ported() -> None:
  pending = pending_repin("crons")
  todo = {r["path"] for r in _manifest("crons.csv") if r["status"] not in ("done", "replaced", "dropped")}
  assert {p.path for p in CRON_PLACEHOLDERS} - pending == todo - pending


def test_every_placeholder_is_a_registered_stub_of_its_owner() -> None:
  stubs = {r["stub"]: r for r in _manifest("stubs/events.csv")}
  crons = {r["path"]: r for r in _manifest("crons.csv")}
  pending = pending_repin("crons")
  for p in CRON_PLACEHOLDERS:
    if p.path in pending:
      continue
    stub = stubs[f"api.worker.cron_placeholders.{p.function_name}"]
    assert (stub["owner_module"], stub["ts_source"]) == (p.module, p.ts_source)
    assert (crons[p.path]["module"], crons[p.path]["schedule"]) == (p.module, p.schedule)


@pytest.mark.asyncio
@pytest.mark.parametrize("placeholder", CRON_PLACEHOLDERS, ids=lambda p: p.actor_name)
async def test_placeholder_raises_port_stub_and_never_retries(placeholder: Any) -> None:
  fn = getattr(cron_placeholders, placeholder.function_name)
  with pytest.raises(PortStub) as raised:
    await fn.__wrapped__()
  assert raised.value.source == placeholder.ts_source
  actor = scheduler_middleware.cron_triggers[[f.__self__.actor_name for f, _ in scheduler_middleware.cron_triggers].index(placeholder.actor_name)][0].__self__
  assert actor.options["max_retries"] == 0


def test_day_of_week_follows_crontab_numbering() -> None:
  # Vercel's '15 4 * * 1' is Monday; APScheduler's own numbering would read 1 as Tuesday.
  start = datetime(2026, 11, 15, tzinfo=UTC)  # a Sunday
  fire = crontab_trigger("15 4 * * 1").get_next_fire_time(None, start)
  assert fire == datetime(2026, 11, 16, 4, 15, tzinfo=UTC)
  assert crontab_trigger("0 0 * * 0").get_next_fire_time(None, start) == start
  assert crontab_trigger("0 0 * * 7").get_next_fire_time(None, start) == start
  assert crontab_trigger("0 0 * * 1-5").get_next_fire_time(None, start) == datetime(2026, 11, 16, tzinfo=UTC)
