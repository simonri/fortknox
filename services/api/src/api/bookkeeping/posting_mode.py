"""The posting port's business-event mode (src/lib/posting/mode.ts).

Stub (PLAN 4.10): bookkeeping.api.18 ports the posting port. Needed by platform.tests.10
(tests/integrity/test_pg_posting_parity_blocks.py, the shadow and strict cases). The TS read POSTING_EVENTS from the
environment; unset or unknown is off.
"""

from collections.abc import Mapping
from typing import Literal

from api.common.port_stub import PortStub

type PostingEventsMode = Literal["off", "shadow", "strict"]


def posting_events_mode(env: Mapping[str, str] | None = None) -> PostingEventsMode:
  """postingEventsMode."""
  raise PortStub("src/lib/posting/mode.ts:postingEventsMode")
