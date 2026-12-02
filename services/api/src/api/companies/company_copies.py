"""Telling apart companies a user holds more than once (orderCompanyCopies of src/lib/company/company-copies.ts,
ported early by tenancy.delta.01; the created-line formatters of the same file are the web's).

A copy usually shares both its name and its org number with the company it copies, so neither separates them; when
each was created does.
"""

from collections.abc import Callable, Sequence
from datetime import datetime


def order_company_copies[T](rows: Sequence[T], *, created_at: Callable[[T], datetime | None], row_id: Callable[[T], str]) -> list[T]:
  """A defined order for a user's copies of one company: oldest first, a row without a created time last, ties by
  id. The order never depends on what the database happened to return."""

  def key(row: T) -> tuple[bool, float, str]:
    created = created_at(row)
    return (created is None, created.timestamp() if created is not None else 0.0, row_id(row))

  return sorted(rows, key=key)
