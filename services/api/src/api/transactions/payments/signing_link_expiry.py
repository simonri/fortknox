"""When a payment signing link runs out (port of src/lib/payments/orders/signing-link-expiry.ts, ported early by
banking.api.10; Intl's sv-SE month names and Stockholm time)."""

from datetime import datetime
from zoneinfo import ZoneInfo

_MONTHS = ("januari", "februari", "mars", "april", "maj", "juni", "juli", "augusti", "september", "oktober", "november", "december")
_STOCKHOLM = ZoneInfo("Europe/Stockholm")


def format_signing_link_expiry(iso: str) -> str:
  """When a payment signing link runs out, the way a Swedish reader says it: "17 oktober 2026 kl. 14:05", in
  Stockholm time. The mail and the page at /betala/<token> say the same."""
  at = datetime.fromisoformat(iso).astimezone(_STOCKHOLM)
  return f"{at.day} {_MONTHS[at.month - 1]} {at.year} kl. {at:%H:%M}"
