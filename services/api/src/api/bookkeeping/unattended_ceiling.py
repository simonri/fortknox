"""An API key's unattended commit ceiling at the commit doors (port of src/lib/bookkeeping/unattended-ceiling.ts,
bookkeeping.api.16; ported early by bookkeeping.delta.20, whose engine refuses through it).

A key credential with an unattended_commit_limit commits nothing whose debit total is above it: the refusal comes
before the voucher number is drawn, so the draft stays a draft (createJournalEntry asks before it writes one).
"""

import math
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.actor_context import CommitActor, get_actor
from api.bookkeeping.service import UnattendedCommitLimitExceededError
from api.money import round_ore, to_double

_KEY_CREDENTIALS = ("api_key", "mcp_oauth", "service_account")
_CURRENT = object()


def _unattended_ceiling(actor_type: str | None, limit: Any) -> Decimal | None:
  """unattendedCeiling (src/lib/pending-operations/unattended-limit.ts, owned by the pending-operations port): the
  limit of a key credential, None for any other actor or a missing, non-finite or non-positive limit."""
  if limit is None or isinstance(limit, bool) or not isinstance(limit, int | float | Decimal):
    return None
  if not math.isfinite(to_double(limit)) or limit <= 0:
    return None
  return Decimal(limit) if actor_type in _KEY_CREDENTIALS else None


def _actor(actor: Any) -> CommitActor | None:
  return get_actor() if actor is _CURRENT else actor


def actor_unattended_ceiling(actor: Any = _CURRENT) -> Decimal | None:
  """The SEK ceiling the acting credential may commit without a person, or None when nothing limits it."""
  current = _actor(actor)
  return _unattended_ceiling(current.type if current else None, current.unattended_commit_limit if current else None)


def unattended_ceiling_refusal(amount: Any, actor: Any = _CURRENT) -> UnattendedCommitLimitExceededError | None:
  """The refusal for committing `amount` (its absolute value, to the öre) under the actor's ceiling, or None."""
  ceiling = actor_unattended_ceiling(actor)
  if ceiling is None:
    return None
  attempted = round_ore(abs(to_double(amount)))
  return UnattendedCommitLimitExceededError(attempted, ceiling) if attempted > ceiling else None


def _js_number(value: Any) -> float:
  if value is None or value == "":
    return 0.0
  try:
    number = to_double(value)
  except (ArithmeticError, ValueError):
    return 0.0
  return 0.0 if math.isnan(number) else number


def debit_total(lines: Iterable[Mapping[str, Any]]) -> Decimal:
  """The verifikat's size: its debits summed left to right as doubles, to the öre."""
  total = 0.0
  for line in lines:
    total += _js_number(line.get("debit_amount"))
  return round_ore(total)


def assert_lines_within_unattended_ceiling(lines: Iterable[Mapping[str, Any]], actor: Any = _CURRENT) -> None:
  """Raise UnattendedCommitLimitExceededError when the lines' debit total is above the actor's ceiling."""
  refusal = unattended_ceiling_refusal(debit_total(lines), actor)
  if refusal is not None:
    raise refusal


async def entry_debit_total(session: AsyncSession, entry_id: str) -> Decimal:
  """The debit total of a stored draft's lines."""
  rows = await session.execute(text("SELECT debit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid) ORDER BY id"), {"id": entry_id})
  return debit_total({"debit_amount": r[0]} for r in rows)


async def entry_unattended_ceiling_refusal(session: AsyncSession, entry_id: str, actor: Any = _CURRENT) -> UnattendedCommitLimitExceededError | None:
  """The refusal for committing the stored draft under the actor's ceiling; the lines are read only when a ceiling
  applies."""
  current = _actor(actor)
  if actor_unattended_ceiling(current) is None:
    return None
  return unattended_ceiling_refusal(await entry_debit_total(session, entry_id), current)
