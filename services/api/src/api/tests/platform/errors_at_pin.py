"""The lib/errors test cases platform.delta.04 brought to the f55bc8614 pin whose subjects arrive with later delta
chunks. get-error-message.ts, get-structured-error.ts and refusal.ts reached the pin with platform.delta.05 and the
structured-errors.ts registry with platform.delta.06, so the errors subjects themselves hold nothing back any more:
what is left is `also`, another subject's delta row a case still waits for (behind_pin, strict), such as
invoice-payment-accounts.ts or bookkeeping's errors.ts.

When a chunk closes, a case its subject brought to the pin turns XPASS and fails the suite: that executor takes the
mark off the case (or narrows it to the subjects still open).
"""

from collections.abc import Callable
from typing import Any

import pytest
from api.tests.port_manifest import behind_pin

ERROR_SUBJECTS: tuple[str, ...] = ()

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
