"""The company lives through its own dates (tests/sim/clock.ts): while an event plays, this process's clock answers that
day, noon UTC, so everything the product dates "today" (a credit note, a delivery, a default payment date) lands where it
would have. Postgres keeps its own clock: created_at and the audit log show when the build ran, which is the truth about
those rows."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

import time_machine


def _noon(day: str) -> datetime:
  return datetime.fromisoformat(f"{day}T12:00:00").replace(tzinfo=UTC)


@contextmanager
def sim_clock(first_day: str) -> Iterator[Callable[[str], None]]:
  """Stand still on `first_day`; what it yields moves the clock to another day. time.monotonic() runs on."""
  with time_machine.travel(_noon(first_day), tick=False) as clock:
    yield lambda day: clock.move_to(_noon(day))
