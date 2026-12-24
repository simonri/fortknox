"""Supersede sibling bank connections (port of src/extensions/general/enable-banking/lib/supersede.ts:
finishBankSupersession; ported early by banking.api.01 for the Enable Banking callback). The supersede_bank_connections RPC it
pairs with is api.cash_accounts.supersession.
"""

from collections.abc import Mapping, Sequence
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.supersession import supersede_bank_connections
from api.events.bus import event_bus
from api.events.types import BankConnectionSuperseded, event
from api.open_banking import session_revocation

log = structlog.get_logger("enable-banking/supersede")


async def finish_bank_supersession(session: AsyncSession, input_: Mapping[str, Any], superseded: Sequence[Mapping[str, Any]]) -> None:
  """External effects after the caller's transaction committed: revoke each superseded consent nobody holds any
  more, then emit bank_connection.superseded per sibling. `input_`: {companyId, userId, newConnectionId, bankName,
  newSessionId}."""
  sessions = list(dict.fromkeys(row["session_id"] for row in superseded if row.get("session_id") and row["session_id"] != input_.get("newSessionId")))
  for session_id in sessions:
    try:
      await session_revocation.revoke_unused_session(session, session_id)
    except Exception:
      log.warning("upstream consent cleanup was not confirmed after supersession", newConnectionId=input_.get("newConnectionId"))
  for sibling in superseded:
    try:
      await event_bus.emit(
        event(
          BankConnectionSuperseded(
            connection_id=sibling["id"],
            superseded_by_id=input_["newConnectionId"],
            bank_name=input_.get("bankName"),
            user_id=input_["userId"],
            company_id=input_["companyId"],
          )
        ),
        session=session,
      )
    except Exception as error:
      log.error("failed to emit bank_connection.superseded", error=str(error), siblingId=sibling["id"])  # noqa: TRY400 - the TS log.error


__all__ = ["finish_bank_supersession", "supersede_bank_connections"]
