"""The missing-column check of lib/pending-operations/agent-reason.ts (agent.api.24).

Stub (PLAN 4.10) with the TS body, a pure one-liner: api.common.observability.trace_column (platform.api.10) reads it
on every traced write, so it answers as the TS does rather than raising PortStub. The owner ports the rest of the file.
"""

from collections.abc import Mapping
from typing import Any


def is_missing_column_error(error: Mapping[str, Any] | None) -> bool:
  """PGRST204 on a write, 42703 on a read: the code is live a few minutes before the migration that adds the column
  runs."""
  code = error.get("code") if error else None
  return code in ("PGRST204", "42703")
