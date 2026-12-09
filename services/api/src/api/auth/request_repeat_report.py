"""Names a request that one session keeps repeating (port of src/lib/supabase/request-repeat-report.ts, auth.api.05,
ported early by auth.delta.03 for the session gate).

The gate counts requests per session, method and route on this instance and, when one passes REPEAT_REPORT_THRESHOLD
within a minute, writes one line with what tells a document load, a script's fetch and a prefetch apart: the
Sec-Fetch headers the browser sets itself, the page that sent the request, and the names (never the values) of the
query parameters. A bulk upload can cross the threshold too; the line is a description, not an alarm.
"""

from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from api.auth.proxy_timing import now_ms, proxy_route_template

WINDOW_MS = 60_000
# Five a second for a minute: a page load fans out a few dozen requests, a poller sends one every few seconds.
REPEAT_REPORT_THRESHOLD = 300
MAX_KEYS = 2_000


class _Count:
  __slots__ = ("count", "since")

  def __init__(self, since: int) -> None:
    self.since = since
    self.count = 0


_counts: dict[str, _Count] = {}


def reaches_repeat_threshold(key: str, now: int | None = None) -> bool:
  """Counts one request under `key`. True exactly once per window, on the request that reaches the threshold."""
  current = now_ms() if now is None else now
  entry = _counts.get(key)
  if entry is None or current - entry.since >= WINDOW_MS:
    _counts.pop(key, None)
    if len(_counts) >= MAX_KEYS:
      oldest = next(iter(_counts), None)
      if oldest is not None:
        del _counts[oldest]
    entry = _Count(current)
    _counts[key] = entry
  entry.count += 1
  return entry.count == REPEAT_REPORT_THRESHOLD


def _header(headers: Mapping[str, str], name: str) -> str | None:
  lowered = name.lower()
  for key, value in headers.items():
    if key.lower() == lowered:
      return value
  return None


def _origin(url: str) -> str | None:
  """`new URL(url).origin`, or None for a value that is not an absolute URL."""
  try:
    parts = urlsplit(url)
  except ValueError:
    return None
  if not parts.scheme or not parts.netloc:
    return None
  default_port = {"http": 80, "https": 443}.get(parts.scheme.lower())
  port = parts.port if parts.port is not None and parts.port != default_port else None
  return f"{parts.scheme.lower()}://{(parts.hostname or '').lower()}{f':{port}' if port else ''}"


def describe_repeated_request(*, method: str, url: str, headers: Mapping[str, str]) -> dict[str, Any]:
  """What tells a document load, a script's fetch and a prefetch apart, without any value a user typed."""
  referer_path: str | None = None
  referer = _header(headers, "referer")
  if referer:
    referer_origin = _origin(referer)
    if referer_origin is not None:
      # As a route template: a referring page can carry a token in its path.
      referer_path = proxy_route_template(urlsplit(referer).path or "/") if referer_origin == _origin(url) else referer_origin
  user_agent = _header(headers, "user-agent")
  purpose = _header(headers, "sec-purpose")
  return {
    "method": method,
    "fetchDest": _header(headers, "sec-fetch-dest"),
    "fetchMode": _header(headers, "sec-fetch-mode"),
    "fetchSite": _header(headers, "sec-fetch-site"),
    "purpose": purpose if purpose is not None else _header(headers, "purpose"),
    "refererPath": referer_path,
    "queryKeys": sorted({key for key, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True)}),
    "userAgent": user_agent[:160] if user_agent is not None else None,
    "windowSeconds": WINDOW_MS // 1000,
    "count": REPEAT_REPORT_THRESHOLD,
  }


def reset_repeat_report_for_tests() -> None:
  """Test seam: forget every count."""
  _counts.clear()
