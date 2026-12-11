"""The Swedish month names (port of lib/dates/swedish-months.ts), lowercase as they are written mid-sentence
("lönespecifikation för juni 2026"). One list for the payroll documents and emails."""

SWEDISH_MONTH_NAMES: tuple[str, ...] = (
  "januari",
  "februari",
  "mars",
  "april",
  "maj",
  "juni",
  "juli",
  "augusti",
  "september",
  "oktober",
  "november",
  "december",
)


def swedish_month_name(month: int) -> str | None:
  """The name of month 1-12. Outside that range None, as the TS's array index reads undefined (a month of 0 must not
  wrap around to the end of the list)."""
  return SWEDISH_MONTH_NAMES[month - 1] if 1 <= month <= 12 else None
