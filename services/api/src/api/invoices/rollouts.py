"""src/lib/invoices/send-order-rollout.ts: who sees Vägar, the send order on Försäljning, Utskick, while the company has no
saved order.

INVOICE_SEND_ORDER_USER_IDS (FORTKNOX_INVOICE_SEND_ORDER_USER_IDS) lists the users (comma-separated ids, or `*` for
everyone); unset or empty means nobody, so a deploy never changes the page for anyone. A company with a saved order
(company_settings.invoice_send_order) sees it whatever the list says, and the order applies to every company that has one.
"""

from typing import Literal

from api.common.zod import js_trim
from api.settings import settings


def send_order_rollout() -> Literal["all"] | list[str]:
  """The users in the rollout: "all" for `*`, else the listed ids (lowercased, each once)."""
  raw = js_trim(settings.INVOICE_SEND_ORDER_USER_IDS or "")
  if not raw:
    return []
  if raw == "*":
    return "all"
  return list(dict.fromkeys(part for part in (js_trim(s) for s in raw.lower().split(",")) if part))


def is_send_order_setup_enabled(user_id: str | None) -> bool:
  """Whether this user sees the send order on Utskick without a saved order."""
  if not user_id:
    return False
  rollout = send_order_rollout()
  return rollout == "all" or user_id.lower() in rollout
