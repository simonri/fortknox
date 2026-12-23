"""Booking-time warnings a block adds to a typed verifikat: what only the block can tell about it (the moms of a period
already declared), asked by the confirm-before-posting guard (api.bookkeeping.voucher_warnings_guard) beside its own
plausibility and duplicate checks, and confirmed the same way (port of src/lib/bookkeeping/voucher-block-warnings.ts).

The rules are the blocks' own and the ledger sits below them, so this file is the ledger's side of the contract and
imports none of them: the list itself is wired in api.common.composition.voucher_block_warnings.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NotRequired, Protocol, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession


class ReplacedVoucher(TypedDict):
  entry_date: str
  lines: Sequence[Mapping[str, Any]]


class VoucherBlockWarningInput(TypedDict):
  entry_date: str
  """The date the verifikat posts on; '' when a rättelse takes its original's."""
  lines: Sequence[Mapping[str, Any]]
  replaces: NotRequired[ReplacedVoucher | None]
  """The verifikat a rättelse replaces: its storno posts these lines reversed on this date. Absent for a new verifikat."""
  opening_balance: NotRequired[bool]
  """The verifikat is an ingående balans, or the rättelse of one: a block that reads opening balances by a rule of
  their own is told."""


class WarnAboutVoucher(Protocol):
  async def __call__(self, session: AsyncSession, company_id: UUID | str, input: VoucherBlockWarningInput, /) -> dict[str, Any] | None:  # noqa: A002 (the TS name)
    """The block's warning (code, message_sv, message_en, details) for the verifikat, or None when it has none. Raises
    when it cannot tell; the guard never lets that stop a booking."""
    ...


@dataclass(frozen=True, slots=True)
class VoucherBlockWarning:
  id: str
  """Stable, kebab-case."""
  module: str
  """The lib/modules id of the block that owns the rule (Accounted's module ids, verbatim)."""
  warn: WarnAboutVoucher
