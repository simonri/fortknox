"""Client IP helpers (port of lib/api/ip.ts).

`truncate_ip` cuts a client IP to a privacy-preserving prefix for rate limiting and forensic logging: IPv4 to its
/24, IPv6 to its /48. Enough for abuse correlation, not enough to identify a point of presence.
"""

import re

from starlette.datastructures import Headers

_V4 = re.compile(r"(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})", re.ASCII)
_V6 = re.compile(r"([0-9a-f]{1,4}:[0-9a-f]{1,4}:[0-9a-f]{1,4}):", re.ASCII | re.IGNORECASE)


def truncate_ip(ip: str | None) -> str | None:
  if not ip:
    return None
  # IPv4: octets must be 0-255, then the last one is dropped -> "203.0.113.0/24". Out-of-range octets mean a
  # spoofed or malformed header; refuse to log a pseudo-IP that would pollute abuse-pattern analysis.
  v4 = _V4.fullmatch(ip)
  if v4:
    octets = [int(part, 10) for part in v4.groups()]
    if all(0 <= o <= 255 for o in octets):
      return f"{octets[0]}.{octets[1]}.{octets[2]}.0/24"
    return None
  # IPv6: keep the first 3 hextets -> "2001:db8:abc::/48"
  v6 = _V6.match(ip)
  if v6:
    return f"{v6.group(1)}::/48"
  return None


def request_client_ip(headers: Headers) -> str | None:
  """The client IP as the request presents it: leftmost `x-forwarded-for` entry, else `x-real-ip`, else None."""
  forwarded = headers.get("x-forwarded-for")
  if forwarded:
    return forwarded.split(",")[0].strip() or None
  return headers.get("x-real-ip")
