"""Attaching a deposit specification's payments to the bank rows that are its deposits. Stub of
src/lib/import/bgmax/attach.ts for api.sie.deposit_specification (PLAN 4.10)."""

from collections.abc import Mapping, Sequence
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def attach_bg_max_deposits(
  session: AsyncSession, *, company_id: UUID, user_id: UUID, deposits: Sequence[Mapping[str, Any]], apply: bool, source: Literal["bgmax", "camt054"] = "bgmax"
) -> dict[str, Any]:
  """attachBgMaxDeposits: match each deposit to its stored bank row and, with `apply`, write its split. Answers the
  AttachSummary under its TS keys (applied, deposits, payments, matched_deposits, ..., outcomes)."""
  raise PortStub("src/lib/import/bgmax/attach.ts:attachBgMaxDeposits")
