"""Enable Banking's PSU headers: the person behind a read, when a person asked for it ("Synka nu", the first import after
the account picker) (port of src/extensions/general/enable-banking/lib/psu-headers.ts, ported early by
banking.delta.07).

Most banks allow a consent four background reads per account and day (PSD2 RTS art. 36(5)). Enable Banking tells a
background read from one the person asked for by these headers alone, and wants every header the bank requires or none.
The cron and the agent sync never send them. A bank that requires more, or refuses the value, answers
PSU_HEADER_NOT_PROVIDED or PSU_HEADER_INVALID; the read is then retried once without the headers.
"""

from collections.abc import Mapping
from typing import Any

from api.common.zod import js_trim


def psu_headers_of(person: Mapping[str, Any] | None) -> dict[str, str] | None:
  """psuHeadersOf: the headers for the person present ({ipAddress, userAgent}), None when either is unknown."""
  ip_address = js_trim((person or {}).get("ipAddress") or "")
  user_agent = js_trim((person or {}).get("userAgent") or "")
  if not ip_address or not user_agent:
    return None
  return {"Psu-Ip-Address": ip_address, "Psu-User-Agent": user_agent}


def is_psu_header_refusal(body: str) -> bool:
  """isPsuHeaderRefusal: a required header is missing, or one has a value the bank does not take."""
  return "PSU_HEADER_NOT_PROVIDED" in body or "PSU_HEADER_INVALID" in body
