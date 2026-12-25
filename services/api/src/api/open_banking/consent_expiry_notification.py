"""The consent expiry mail of an Enable Banking connection (port of
src/extensions/general/enable-banking/lib/consent-expiry-notification.ts, ported early by banking.api.01).

The mail itself is core's (api.transactions.bank_consent_expiry_notification). This adds the one thing that is Enable
Banking's alone: once the switch campaign is on, no consent mail goes for an Enable Banking row. A renewal there is
refused from then on and the feed ends on the deadline anyway.
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.transactions import bank_consent_expiry_notification as core
from api.transactions.bank_feed_switch_campaign import enable_banking_closed_to_new


async def send_consent_expiry_notification(
  session: AsyncSession, connection: Mapping[str, Any], days_left: int | float, is_expired: bool, base_url: str
) -> None:
  if enable_banking_closed_to_new():
    return
  await core.send_consent_expiry_notification(session, connection, days_left, is_expired, base_url)
