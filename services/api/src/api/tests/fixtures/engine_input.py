"""Helpers for the posting port's engine-input parity tests (step 2i): the port of Accounted's tests/engine-input.ts.

A recorded engine call is [arity, ...arguments] with the client as '<supabase>', an absent argument as '<undefined>'
and trailing absent arguments dropped (the ledger adapter always passes createJournalEntry's commitMethod and
rubricVersion positions). With POSTING_EVENTS shadow or strict the port adds only the event link: `businessEvent` in
the engine's options (a posting, a draft, a storno) or `businessEvents` in the storno service's (a correction's two
verifikat).

The recorded strings and the camelCase option keys are the ones in Accounted's *.engine-input.json fixtures, which the
modules porting those tests compare against, so they stay as recorded. Python has no `undefined`: an argument the call
left out is passed as UNDEFINED, so a real None is recorded as null and not as an absent argument.
"""

import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any, Final, TypedDict

from sqlalchemy import event as sa_event
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

RECORDED_SUPABASE: Final = "<supabase>"
RECORDED_UNDEFINED: Final = "<undefined>"


class _Undefined:
  def __repr__(self) -> str:
    return "UNDEFINED"


UNDEFINED: Final = _Undefined()


class RecordedEventLink(TypedDict):
  id: str
  role: str
  onFailure: str


def record_engine_call(args: list[Any]) -> list[Any]:
  """One engine call as an engine-input fixture records it."""
  recorded = [RECORDED_SUPABASE if i == 0 else RECORDED_UNDEFINED if a is UNDEFINED else a for i, a in enumerate(args)]
  while recorded and recorded[-1] == RECORDED_UNDEFINED:
    recorded.pop()
  return [len(recorded), *recorded]


def left_out(args: Sequence[Any]) -> list[Any]:
  """The arguments of an engine call after the producer's own four, None as UNDEFINED: Python's default for the positions the
  TS left undefined (the ledger adapter always passes commitMethod and rubricVersion)."""
  return [UNDEFINED if a is None and i > 3 else a for i, a in enumerate(args)]


async def seed_recorded_company(session: AsyncSession, company_id: str, user_id: str) -> None:
  """The company and the user a fixture names, for the business events written about them (once per test)."""
  await session.execute(
    text("INSERT INTO users (id, auth0_sub, email) VALUES (:u, :e, :e) ON CONFLICT DO NOTHING"), {"u": user_id, "e": f"{user_id}@example.com"}
  )
  await session.execute(
    text("INSERT INTO companies (id, name, entity_type, created_by) VALUES (:c, 'Test AB', 'aktiebolag', :u) ON CONFLICT DO NOTHING"),
    {"c": company_id, "u": user_id},
  )


def _truthy(value: Any) -> bool:
  return value is not None and value is not False and value != 0 and value != ""


def _link_options(call: list[Any]) -> dict[str, Any] | None:
  last = call[-1] if call else None
  if len(call) < 2 or not _truthy(last) or not isinstance(last, dict):
    return None
  return last if "businessEvent" in last or "businessEvents" in last else None


def without_event_links(call: list[Any]) -> list[Any]:
  """A recorded call without the event links the port added: the call it made with the port off."""
  options = _link_options(call)
  if options is None:
    return call
  rest = {k: v for k, v in options.items() if k not in ("businessEvent", "businessEvents")}
  args = [*call[1:-1], *([rest] if rest else [])]
  while args and args[-1] == RECORDED_UNDEFINED:
    args.pop()
  return [len(args), *args]


def event_links_of(call: list[Any]) -> list[RecordedEventLink]:
  """The event links a recorded call carries, in the order of the verifikat they link (storno before correction)."""
  options = _link_options(call)
  if options is None:
    return []
  if _truthy(options.get("businessEvent")):
    return [options["businessEvent"]]
  links = options["businessEvents"]
  return [link for link in (links.get("reversal"), links.get("correction")) if _truthy(link)]


def calls_without_event_links(calls: dict[str, list[list[Any]]]) -> dict[str, list[list[Any]]]:
  """Every call of a run without its event links, per engine function."""
  return {name: [without_event_links(call) for call in calls_] for name, calls_ in calls.items()}


def role_for_kind(kind: Any) -> str:
  """The role a link of an event of this kind carries."""
  return "reversal" if kind == "ledger.storno" else "correction" if kind == "ledger.correction" else "produced"


@contextmanager
def event_inserts(connection: Any) -> Iterator[list[str]]:
  """The business_events inserts sent on the session's connection, the refused ones included."""
  seen: list[str] = []

  def on_execute(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
    if re.match(r'\s*INSERT INTO (public\.)?"?business_events\b', statement, re.IGNORECASE):
      seen.append(statement)

  sa_event.listen(connection, "before_cursor_execute", on_execute)
  try:
    yield seen
  finally:
    sa_event.remove(connection, "before_cursor_execute", on_execute)
