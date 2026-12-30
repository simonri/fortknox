"""Why sending is not on (src/lib/digital-mailboxes/sending-not-active.ts): stubs until channels.api.06 lands."""

from typing import Any

from api.common.port_stub import PortStub


def is_active_sender(connection: dict[str, Any] | None) -> bool:
  """isActiveSender: sending switched on (send_state 'active') with a tenant_ref."""
  raise PortStub("src/lib/digital-mailboxes/sending-not-active.ts:isActiveSender")


def sending_not_active_refusal(provider: str, connection: dict[str, Any] | None) -> dict[str, Any]:
  """sendingNotActiveRefusal: `{code, details: {state}, messageSv, messageEn, remediation}`, code DIGITAL_MAILBOX_SENDING_NOT_ACTIVE
  and state 'off', 'pending' or 'rejected'."""
  raise PortStub("src/lib/digital-mailboxes/sending-not-active.ts:sendingNotActiveRefusal")
