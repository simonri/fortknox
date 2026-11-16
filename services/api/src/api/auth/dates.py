"""`Date.parse` for the ISO strings the auth code reads (app_metadata timestamps)."""

import re
from datetime import UTC, datetime, timedelta, timezone

_ISO = re.compile(
  r"^(?P<y>\d{4})(?:-(?P<mo>\d{2})(?:-(?P<d>\d{2}))?)?" + r"(?:T(?P<h>\d{2}):(?P<mi>\d{2})(?::(?P<s>\d{2})(?:\.(?P<ms>\d+))?)?(?P<tz>Z|[+-]\d{2}:\d{2})?)?$"
)


def js_date_parse(value: str) -> float | None:
  """Milliseconds since the epoch as `Date.parse` reads an ECMAScript date-time string, None where it gives NaN.

  Date-only forms are UTC; a date-time without an offset is local time. Expanded years and V8's legacy fallback
  formats are not read (None): everything that writes these values writes ISO."""
  m = _ISO.match(value)
  if m is None:
    return None
  tz_text = m["tz"]
  if m["h"] is None or tz_text == "Z":
    tz: timezone | None = UTC
  elif tz_text is None:
    tz = None
  else:
    sign = 1 if tz_text[0] == "+" else -1
    tz = timezone(sign * timedelta(hours=int(tz_text[1:3]), minutes=int(tz_text[4:6])))
  hour = int(m["h"] or 0)
  extra = timedelta(0)
  if hour == 24:
    if int(m["mi"]) or int(m["s"] or 0) or int(m["ms"] or 0):
      return None
    hour, extra = 0, timedelta(days=1)
  try:
    parsed = datetime(
      int(m["y"]),
      int(m["mo"] or 1),
      int(m["d"] or 1),
      hour,
      int(m["mi"] or 0),
      int(m["s"] or 0),
      int((m["ms"] or "0")[:3].ljust(3, "0")) * 1000,
      tzinfo=tz,
    )
  except ValueError:
    return None
  if tz is None:
    parsed = parsed.astimezone()
  return (parsed + extra).timestamp() * 1000
