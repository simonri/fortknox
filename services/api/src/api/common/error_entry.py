"""The shape of one structured-error registry entry (StructuredErrorEntry of lib/errors/structured-errors.ts)."""

from dataclasses import dataclass
from typing import Any

type StructuredErrorRemediation = dict[str, Any]
"""{"description", "tool"?, "args"?, "resource"?}: kept as a dict so its key order reaches the response as written."""


@dataclass(frozen=True, slots=True)
class StructuredErrorEntry:
  http_status: int
  message_sv: str
  message_en: str
  remediation: StructuredErrorRemediation | None = None
  # True: agents and clients may retry the same request after a short backoff. None is the TS `undefined`: the
  # entry declares nothing and getStructuredError infers it (`entry?.retryable ?? transient`).
  retryable: bool | None = None
  # True: the thrower composes the Swedish message at runtime and getErrorMessage passes it through verbatim;
  # message_sv is only the fallback for an envelope that carries no message.
  thrown_message_sv: bool = False
