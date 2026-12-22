"""The signer details a bank wants from the browser session (port of src/lib/payments/orders/request-signer.ts, ported
early by banking.delta.07)."""

from starlette.requests import Request

from api.common.ip import request_client_ip
from api.common.zod import js_trim


def signer_from_request(request: Request, personal_number: str | None, psu_authoriser_id: str | None = None) -> dict[str, str | None]:
  """signerFromRequest: the person's IP address and user agent (PSU-IP-Address / PSU-User-Agent, forwarded for the bank's
  own fraud checks) and, when typed, the personnummer and the Nordea Corporate Netbank logon id."""
  authoriser = js_trim(psu_authoriser_id) if psu_authoriser_id else ""
  user_agent = request.headers.get("user-agent")
  signer: dict[str, str | None] = {
    "personalNumber": (js_trim(personal_number) if personal_number else "") or None,
    "ipAddress": request_client_ip(request.headers) or None,
    "userAgent": user_agent[:300] if user_agent is not None else None,
  }
  if authoriser:
    signer["psuAuthoriserId"] = authoriser
  return signer
