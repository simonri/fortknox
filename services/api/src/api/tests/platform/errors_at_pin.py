"""The lib/errors test cases platform.delta.04 brought to the f55bc8614 pin whose subjects arrive with later delta
chunks: get-error-message.ts, get-structured-error.ts and refusal.ts (platform.delta.05) and the structured-errors.ts
registry (platform.delta.06). One message usually lives in both the reader and the registry, so a lagging case waits
for all four (behind_pin, strict); `also` adds another subject's delta row, such as bookkeeping's errors.ts.

When a chunk closes, a case its subject brought to the pin turns XPASS and fails the suite: that executor takes the
mark off the case (or narrows it to the subjects still open).
"""

from collections.abc import Callable
from typing import Any

import pytest
from api.tests.port_manifest import behind_pin

ERROR_SUBJECTS = (
  "src/lib/errors/get-error-message.ts",
  "src/lib/errors/get-structured-error.ts",
  "src/lib/errors/refusal.ts",
  "src/lib/errors/structured-errors.ts",
)

BOOKKEEPING_ERRORS = "src/lib/bookkeeping/errors.ts"


def errors_at_pin(reason: str, *also: str) -> list[pytest.MarkDecorator]:
  """The marks of a case waiting for the errors subjects (and `also`) at the pin: a param's `marks=`."""
  return [behind_pin("files", key, reason) for key in (*ERROR_SUBJECTS, *also)]


def at_pin(reason: str, *also: str) -> Callable[[Any], Any]:
  """`errors_at_pin` as a decorator for a test or a class."""

  def apply(target: Any) -> Any:
    for mark in errors_at_pin(reason, *also):
      target = mark(target)
    return target

  return apply


def pin_value(module: Any, name: str) -> Any:
  """A name the subject at the pin adds, looked up when the case runs so a missing one fails the case (xfail) instead
  of the module's collection."""
  return getattr(module, name)
