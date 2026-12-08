"""When a payment signing link runs out (src/lib/payments/orders/signing-link-expiry.ts).

Stub (PLAN 4.10): needed by platform.api.09 (api.mailer.payment_signing_request_templates); banking.api.15 ports the
file.
"""

from api.common.port_stub import PortStub


def format_signing_link_expiry(iso: str) -> str:
  """When a payment signing link runs out, the way a Swedish reader says it: "17 oktober 2026 kl. 14:05", in
  Stockholm time. The mail and the page at /betala/<token> say the same."""
  raise PortStub("src/lib/payments/orders/signing-link-expiry.ts:formatSigningLinkExpiry")
