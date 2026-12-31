"""Where the company's sending through a digital mailbox stands (port of src/lib/digital-mailboxes/sending-status.ts)."""

from typing import Any, Literal

from api.notifications.digital_mailboxes.types import DigitalMailboxProviderId

# The providers' own names: brand names, the same in every locale.
DIGITAL_MAILBOX_PROVIDER_NAMES: dict[DigitalMailboxProviderId, str] = {"kivra": "Kivra", "billo": "Billo"}

type DigitalMailboxSendingState = Literal["off", "pending", "rejected", "active"]


def sending_state_of(connection: dict[str, Any] | None) -> DigitalMailboxSendingState:
  """Active; pending, while the provider has not accepted Fortknox's access request (the company already sends through it via another
  service); rejected, when it declined that request; off otherwise. Read from `{send_state, send_request}`."""
  if connection is None:
    return "off"
  if connection.get("send_state") == "active":
    return "active"
  return connection.get("send_request") or "off"
