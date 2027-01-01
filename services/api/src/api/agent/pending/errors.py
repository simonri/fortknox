"""Typed errors of the commit path of a pending operation (port of src/lib/pending-operations/errors.ts)."""

from typing import Any


class PartialCommitError(Exception):
  """A step failed after an irreversible one (a posted voucher, a persisted credit note): the operation lands as 'failed_partial', not
  'rejected', with the posted ids in result_data.posted_ids, so an operator can find what was left behind (#842). Never raised before the
  first irreversible step: a clean failure with nothing posted keeps being 'rejected'."""

  def __init__(self, message: str, posted_ids: dict[str, str], cause: Any = None) -> None:
    super().__init__(message)
    self.posted_ids = posted_ids
    """By a stable snake_case label, e.g. reversal_journal_entry_id; persisted as they are."""
    self.cause = cause
    """The failure that interrupted the executor."""
    if isinstance(cause, BaseException):
      self.__cause__ = cause
