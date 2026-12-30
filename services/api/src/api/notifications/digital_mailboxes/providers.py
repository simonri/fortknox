"""The providers this deployment is configured for, and which companies they are open to (src/lib/digital-mailboxes/providers.ts).
The registry itself is a stub until channels.api.06 lands."""

from typing import Any, Literal
from uuid import UUID

from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.notifications.digital_mailboxes.types import DIGITAL_MAILBOX_PROVIDERS, DigitalMailboxProviderId
from api.settings import settings


def get_digital_mailbox_providers() -> dict[str, Any]:
  """getDigitalMailboxProviders: the configured providers by id ('kivra', 'billo'), each with `receiver` (a MailboxReceiver, or
  None), `sender` (a MailboxSender, or None, its members in snake_case) and `config` (`webhookSecret` among it). A provider without
  configuration is absent."""
  raise PortStub("src/lib/digital-mailboxes/providers.ts:getDigitalMailboxProviders")


def digital_mailbox_rollout() -> Literal["all"] | list[str]:
  """Kivra and Billo roll out per company, so a deploy with credentials opens them to one company before everyone.
  DIGITAL_MAILBOX_COMPANY_IDS lists the companies (comma-separated ids, or `*` for everyone); empty means nobody. A company outside
  the rollout sees the doors as "Kommer snart" and cannot connect or start sending; a connection made before it left keeps running."""
  raw = js_trim(settings.DIGITAL_MAILBOX_COMPANY_IDS)
  if raw == "*":
    return "all"
  return list(dict.fromkeys(company_id for part in raw.split(",") if (company_id := js_trim(part))))


def is_digital_mailbox_enabled(company_id: UUID | str | None) -> bool:
  if not company_id:
    return False
  rollout = digital_mailbox_rollout()
  return rollout == "all" or str(company_id) in rollout


def digital_mailbox_availability(company_id: UUID | str | None) -> dict[DigitalMailboxProviderId, dict[str, bool]]:
  """What each provider can do for this company (`{receive, send}`): the doors the UI offers."""
  providers = get_digital_mailbox_providers()
  enabled = is_digital_mailbox_enabled(company_id)

  def door(provider_id: str, member: str) -> bool:
    return enabled and bool((providers.get(provider_id) or {}).get(member))

  return {provider_id: {"receive": door(provider_id, "receiver"), "send": door(provider_id, "sender")} for provider_id in DIGITAL_MAILBOX_PROVIDERS}
