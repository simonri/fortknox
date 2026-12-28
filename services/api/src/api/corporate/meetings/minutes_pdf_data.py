"""What the minutes print (src/lib/bolaget/meetings/minutes-pdf-data.ts, corporate.api.02).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


def minutes_filename(view: Mapping[str, Any]) -> str:
  """minutesFilename. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/meetings/minutes-pdf-data.ts:minutesFilename")
