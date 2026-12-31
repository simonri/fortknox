"""A connection the connected account severed on Stripe's side (port of src/extensions/general/stripe/lib/revoked.ts)."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.events.bus import event_bus
from api.events.types import StripeDisconnected, event
from api.logging import Logger
from api.stripe_payments.repository import StripeRepository


async def mark_connection_revoked_upstream(session: AsyncSession, connection: dict[str, Any], log: Logger) -> None:
  """Mark the connection revoked and land the transition in the audit trail.

  Every sync that talks to Stripe calls this on a revocation error (is_revoked_connection_error), so the settings panel stops showing
  a dead connection as connected and the nightly cron stops polling it. An upstream revocation is the same outward-facing consent
  transition as a user-initiated disconnect, so it emits the same stripe.disconnected event with reason 'revoked_upstream'. The bus
  logs a failing subscriber and never raises, so the audit event cannot block the marking."""
  log.warning("connection revoked upstream; marking revoked", connectionId=connection["id"])
  await StripeRepository(session, connection["company_id"]).update_connection(
    connection["id"], status="revoked", disconnected_at=datetime.now(UTC), error_message="Åtkomsten återkallades hos Stripe."
  )
  await event_bus.emit(
    event(
      StripeDisconnected(
        connection_id=connection["id"],
        stripe_account_id=connection["stripe_account_id"],
        reason="revoked_upstream",
        user_id=connection["user_id"],
        company_id=connection["company_id"],
      )
    ),
    session=session,
  )
