"""The posting port's business-event switch (port of src/lib/posting/mode.ts).

- off (the default, also for an unset or unknown value): the port hands the producer's input to the engine and writes
  nothing else.
- shadow: the port records the business event and the engine links it to the draft before a voucher number is drawn. A
  failed event or link write is logged and the posting goes ahead without it.
- strict: as shadow, but a failed event or link write stops the posting before a voucher number is drawn. Wired and
  tested, NOT to be enabled until every producer is on the port and shadow coverage has held.

Read on every call, never cached: Accounted read POSTING_EVENTS from the environment, here it is
settings.POSTING_EVENTS (FORTKNOX_POSTING_EVENTS).
"""

from collections.abc import Mapping
from typing import Literal, get_args

import structlog

from api.common.zod import js_trim
from api.settings import settings

type PostingEventsMode = Literal["off", "shadow", "strict"]

POSTING_EVENTS_MODES: tuple[PostingEventsMode, ...] = get_args(PostingEventsMode.__value__)

log = structlog.get_logger("posting.mode")
_warned_unknown: str | None = None


def posting_events_mode(env: Mapping[str, str] | None = None) -> PostingEventsMode:
  """postingEventsMode. `env` stands in for the settings (its POSTING_EVENTS key)."""
  global _warned_unknown
  configured = settings.POSTING_EVENTS if env is None else env.get("POSTING_EVENTS", "")
  raw = js_trim(configured).lower()
  for mode in POSTING_EVENTS_MODES:
    if raw == mode:
      return mode
  if raw and _warned_unknown != raw:
    _warned_unknown = raw
    log.warning("POSTING_EVENTS has an unknown value; the posting port stays off", value=raw)
  return "off"
