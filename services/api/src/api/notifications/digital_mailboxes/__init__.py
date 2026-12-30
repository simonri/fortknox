"""Digital mailboxes (port of src/lib/digital-mailboxes: Kivra and Billo). One module per TS file; the names other modules call are
re-exported here. Rows and results are dicts with the TS's field names: a digital_mailbox_connections row carries its values as
PostgREST's JSON did (uuids and timestamps as text).

What is still a stub raises PortStub until the rest of channels.api.05 and channels.api.06 land (PLAN 4.10); the owner replaces the
body and keeps the signature."""

from api.notifications.digital_mailboxes.billo import parse_billo_webhook
from api.notifications.digital_mailboxes.connect import on_kivra_integration_created, on_kivra_integration_deleted
from api.notifications.digital_mailboxes.connections import find_receiving_connection, get_connection
from api.notifications.digital_mailboxes.http import DigitalMailboxApiError
from api.notifications.digital_mailboxes.identifiers import payslip_employer_contact, personnummer12, phone_to_e164
from api.notifications.digital_mailboxes.kivra import parse_kivra_webhook, verify_kivra_webhook_signature
from api.notifications.digital_mailboxes.providers import get_digital_mailbox_providers
from api.notifications.digital_mailboxes.receive import deliver_mailbox_document, resolve_inbox_owner
from api.notifications.digital_mailboxes.sending_not_active import is_active_sender, sending_not_active_refusal

__all__ = [
  "DigitalMailboxApiError",
  "deliver_mailbox_document",
  "find_receiving_connection",
  "get_connection",
  "get_digital_mailbox_providers",
  "is_active_sender",
  "on_kivra_integration_created",
  "on_kivra_integration_deleted",
  "parse_billo_webhook",
  "parse_kivra_webhook",
  "payslip_employer_contact",
  "personnummer12",
  "phone_to_e164",
  "resolve_inbox_owner",
  "sending_not_active_refusal",
  "verify_kivra_webhook_signature",
]
