"""The digital mailbox providers this deployment is configured for, and which companies they are open to (port of
src/lib/digital-mailboxes/providers.ts). Each direction of a provider is None on its own: a deployment with only Kivra's Partner API
client receives from Kivra and sends nowhere. Kivra and Billo issue the credentials to the operator, so a self-hosted operator brings
their own, or none, and the doors stay hidden."""

from functools import cache
from typing import Any, Literal
from uuid import UUID

from api.common.zod import js_trim
from api.notifications.digital_mailboxes.billo import create_billo_provider, read_billo_config_from_env
from api.notifications.digital_mailboxes.kivra import create_kivra_provider, read_kivra_config_from_env
from api.notifications.digital_mailboxes.types import DIGITAL_MAILBOX_PROVIDERS, DigitalMailboxProviderId
from api.settings import settings


@cache
def get_digital_mailbox_providers() -> dict[str, Any]:
  """The configured providers by id ('kivra', 'billo'), each `{id, config, receiver, sender}`; one without credentials is absent. Built
  once per process, so their token caches live as long as it does (`cache_clear` forgets them)."""
  kivra, billo = read_kivra_config_from_env(), read_billo_config_from_env()
  return {**({"kivra": create_kivra_provider(kivra)} if kivra else {}), **({"billo": create_billo_provider(billo)} if billo else {})}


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
