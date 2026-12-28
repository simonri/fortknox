"""The aktiebok replayed from its entries (src/lib/bolaget/register-state.ts, corporate.api.04).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from api.common.port_stub import PortStub

type ShareRegisterErrorCode = Literal[
  "SHARE_REGISTER_RANGE_TAKEN",
  "SHARE_REGISTER_NOT_HELD",
  "SHARE_REGISTER_RATIO_MISALIGNED",
  "SHARE_REGISTER_NOTE_INVALID",
  "SHARE_REGISTER_CORRECTION_INVALID",
]


class ShareRegisterError(Exception):
  """Why an entry cannot be held, with the code the database raises for the same reason."""

  def __init__(self, code: ShareRegisterErrorCode, message: str, event_number: int | None = None) -> None:
    self.code = code
    self.event_number = event_number
    super().__init__(message)


def replay_share_register(events: Sequence[Mapping[str, Any]], as_of: str | None = None) -> Any:
  """replayShareRegister: The holdings after the entries dated on or before `as_of` (all when None). Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/register-state.ts:replayShareRegister")


def summarize_holdings(ranges: Sequence[Mapping[str, Any]], classes: Sequence[Mapping[str, Any]]) -> Any:
  """summarizeHoldings: {total_shares, total_votes, holders, classes} of the ranges. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/register-state.ts:summarizeHoldings")
