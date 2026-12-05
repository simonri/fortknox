"""The tax calendar's helpers (port of src/lib/calendar/utils.ts, tax.api.01).

Stub (PLAN 4.10): tax owns the port; the past-due doors test (platform.delta.03) needs it.
"""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


def is_deadline_overdue(deadline: Mapping[str, Any]) -> bool:
  """An open deadline past its due date on the Swedish day."""
  raise PortStub("src/lib/calendar/utils.ts:isDeadlineOverdue")
