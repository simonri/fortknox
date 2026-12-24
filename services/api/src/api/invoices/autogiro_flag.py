"""src/lib/invoices/autogiro/flag.ts (ported early by invoicing.api.15): Autogiro rolls out per company. It moves customers'
money, so it opens to the pilot first and to everyone once real debits have run.

AUTOGIRO_COMPANY_IDS (FORTKNOX_AUTOGIRO_COMPANY_IDS) lists the companies (comma-separated ids as written, or `*` for
everyone); unset means nobody, so a deploy never turns it on for anyone. What a company already holds (its mandates, its
debits, the reports on them) stays readable whatever the flag says; the flag gates starting.
"""

from typing import Literal
from uuid import UUID

from api.common.zod import js_trim
from api.settings import settings


def autogiro_rollout() -> Literal["all"] | list[str]:
  raw = js_trim(settings.AUTOGIRO_COMPANY_IDS or "")
  if not raw:
    return []
  if raw == "*":
    return "all"
  return list(dict.fromkeys(part for part in (js_trim(s) for s in raw.split(",")) if part))


def is_autogiro_enabled(company_id: UUID | str | None) -> bool:
  """Whether this company can set up Autogiro and write files for Bankgirot."""
  if not company_id:
    return False
  rollout = autogiro_rollout()
  return rollout == "all" or str(company_id) in rollout
