"""The mark on a proposal the system closed because its bank row was booked another way (port of
src/lib/pending-operations/handled-elsewhere.ts; written by resolve_handled)."""

from collections.abc import Mapping
from typing import Any, Final

# result_data.reason on the operations closed that way.
HANDLED_ELSEWHERE_REASON: Final = "already_booked"


def is_handled_elsewhere(operation: Mapping[str, Any]) -> bool:
  result = operation.get("result_data") or {}
  return operation["status"] == "rejected" and result.get("auto_rejected") is True and result.get("reason") == HANDLED_ELSEWHERE_REASON
