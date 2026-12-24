"""Where the person comes back after signing payments on the bank's own page (the redirect method; port of
src/lib/payments/orders/return-url.ts, whose browser half, reading and stripping the parameters, is
apps/web/src/lib/payments/orders/return-url.ts).

The bank gets the Betalningar page on the app origin with the signing named, and sends the browser back to it with `state` (the same batch
id), `result` (ok or error) and `code` added. The URL carries only the batch id and a result flag, never the outcome itself: the truth
comes from polling the authorisation, exactly as for a QR signing."""

from urllib.parse import urlencode

PAYMENT_SIGNING_RETURN_PARAM = "signing"
"""The query parameter that names the signing batch on the return."""

PAYMENT_SIGNING_RETURN_PATH = "/payments"
"""The page the person comes back to: the only one that shows signings."""


def payment_signing_return_url(origin: str, batch_id: str, path: str = PAYMENT_SIGNING_RETURN_PATH) -> str:
  """paymentSigningReturnUrl: Betalningar on `origin` with the batch named. `path` is the payment signing link's own page
  (/betala/<token>), built by the token routes from the link and never from a request body."""
  return f"{origin.rstrip('/')}{path}?{urlencode({PAYMENT_SIGNING_RETURN_PARAM: batch_id})}"
