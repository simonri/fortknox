"""src/lib/measures/explain.ts (reports.api.11): tiesOut, ported ahead for the unexplained checks; the rest is reports'."""

from api.money import Number, round_ore, to_double


def ties_out(total: Number, value: Number, addends: int) -> bool:
  """tiesOut: a breakdown's sum equals the figure. Each rounded addend may be off by half an öre, so the tolerance
  grows with the number of addends."""
  return abs(to_double(round_ore(total)) - to_double(value)) <= 0.005 * max(1, addends) + 1e-9
