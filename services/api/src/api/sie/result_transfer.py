"""Last year's result, still on the result account in the books where the file's #IB has moved it. Stubs of
src/lib/import/sie-result-transfer.ts (import_export.api.20) for the finished import job (PLAN 4.10)."""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.actor_context import CommitActor
from api.common.port_stub import PortStub
from api.sie.notices import ImportNotice

_SOURCE = "src/lib/import/sie-result-transfer.ts"


async def book_file_result_transfer(
  session: AsyncSession,
  *,
  company_id: UUID,
  fiscal_period_id: UUID,
  user_id: UUID,
  actor: CommitActor | None,
  differences: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
  """bookFileResultTransfer: book the year-end's omföring when the opening balance differs from the file by exactly that
  move; `{entryId, voucher, date, from, to, amount}`, or None when it is something else."""
  # The omföring differs on exactly two accounts.
  if len(differences) != 2:
    return None
  raise PortStub(f"{_SOURCE}:bookFileResultTransfer")


def result_transfer_notice(transfer: Mapping[str, Any]) -> tuple[str, ImportNotice]:
  """resultTransferNotice: the import result's warning text and its notice."""
  raise PortStub(f"{_SOURCE}:resultTransferNotice")
