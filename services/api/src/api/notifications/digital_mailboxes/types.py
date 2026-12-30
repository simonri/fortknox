"""The providers (port of the values of src/lib/digital-mailboxes/types.ts; the provider interfaces land with channels.api.06)."""

from typing import Any, Literal, TypeGuard

type DigitalMailboxProviderId = Literal["kivra", "billo"]

DIGITAL_MAILBOX_PROVIDERS: tuple[DigitalMailboxProviderId, ...] = ("kivra", "billo")


def is_digital_mailbox_provider(value: Any) -> TypeGuard[DigitalMailboxProviderId]:
  return isinstance(value, str) and value in DIGITAL_MAILBOX_PROVIDERS
