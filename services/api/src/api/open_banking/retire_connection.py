"""Remove one bank connection the way "Ta bort anslutningen" does (port of
src/extensions/general/enable-banking/lib/retire-connection.ts, ported early by banking.api.03). One path for every
caller: the disconnect route, and a fresh connect that meets a connection with nothing left to pick.

The local disconnect commits first, in one checked transaction; a refusal there raises for the caller to answer. The
upstream consent cleanup and the audit event follow the commit and are best effort: the local disconnect already
stands, and the revocation claim fences a later attachment. Each Supabase call was its own committed call in the TS;
here the disconnect commits the caller's session before the provider is asked for anything.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts import configuration
from api.common.js_error import error_with
from api.events.bus import event_bus
from api.events.types import BankConnectionRevoked, CoreEvent, event
from api.open_banking import session_revocation
from api.transactions.bank_aggregator import ENABLE_BANKING_AGGREGATOR, aggregator_of


async def retire_bank_connection(
  session: AsyncSession,
  company_id: str,
  user_id: str,
  connection_id: str,
  log: Any,
  emit: Callable[[CoreEvent], Awaitable[None]] | None = None,
) -> None:
  """`log` needs warn and error; `emit` is the route's emitter, the process-wide event bus when omitted."""
  snapshot = await configuration.read_bank_configuration(session, company_id, connection_id)
  # Only an Enable Banking connection is retired here: its consent is revoked at Enable Banking below. An Open Payments one
  # has its own disconnect.
  if aggregator_of(snapshot["connection"]) != ENABLE_BANKING_AGGREGATOR:
    raise error_with("Bank connection not found", code="NOT_FOUND")
  connection = await configuration.disconnect_bank_connection(session, company_id, user_id, connection_id, snapshot["token"])
  await session.commit()

  # Both local writes have committed. The all-company claim prevents a new holder attaching before provider HTTP.
  if connection.get("session_id"):
    try:
      await session_revocation.revoke_unused_session(session, connection["session_id"])
    except Exception:
      # The local disconnect remains committed if upstream cleanup fails; the claim records the provider failure.
      log.warn(
        "[enable-banking] Upstream consent cleanup was not confirmed",
        {"connectionId": connection_id, "userId": user_id, "companyId": company_id},
      )

  try:
    emitter = emit if emit is not None else _default_emit(session)
    await emitter(
      event(
        BankConnectionRevoked(
          connection_id=connection["connection_id"],
          bank_name=connection.get("bank_name"),
          user_id=user_id,
          company_id=company_id,
        )
      )
    )
  except Exception as emit_error:
    log.error(  # noqa: TRY400 - the TS log.error
      "[enable-banking] Failed to emit revoke event",
      {"errorMessage": str(emit_error), "connectionId": connection["connection_id"], "userId": user_id, "companyId": company_id},
    )


def _default_emit(session: AsyncSession) -> Callable[[CoreEvent], Awaitable[None]]:
  async def emit(core_event: CoreEvent) -> None:
    await event_bus.emit(core_event, session=session)

  return emit
