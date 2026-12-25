"""When a kvittens cron raises the failures it keeps meeting at error level (lib/cron-error-slot.ts).

A pending declaration never expires, so one Skatteverket keeps refusing is in every run until a person acts. The run that
starts within the first interval of each six-hour UTC window raises; every other run logs the same counts at warn."""

CRON_ERROR_WINDOW_MS = 6 * 60 * 60 * 1000


def cron_run_raises_errors(run_started_at_ms: float, cron_interval_ms: int) -> bool:
  """True for the one run per window that raises. `cron_interval_ms` is the time between two scheduled runs."""
  return run_started_at_ms % CRON_ERROR_WINDOW_MS < cron_interval_ms
