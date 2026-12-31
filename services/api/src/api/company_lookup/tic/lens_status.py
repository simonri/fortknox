"""Whether a Lens document describes a firm that no longer trades (port of src/extensions/general/tic/lib/lens-status.ts)."""

from collections.abc import Mapping
from typing import Any


def is_lens_document_ceased(doc: Mapping[str, Any]) -> bool:
  """Lens's current state, `activityStatus`, wins; `isCeased` is only the fallback when that state is missing or unknown. The two disagree
  when a sole trader restarts under a registration struck off years ago: Lens keeps the old isCeased=true next to activityStatus 'isActive'
  and live F-skatt and moms."""
  status = doc.get("activityStatus")
  if status == "isActive":
    return False
  if status == "isNoLongerActive":
    return True
  return bool(doc.get("isCeased"))
