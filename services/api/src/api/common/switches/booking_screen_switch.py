"""BOOKING_SCREEN_COMPANY_IDS: the booking screen at /bokfor, per company. Port of src/lib/env/booking-screen-switch.ts.

Unset = nobody; `*` opens it for every company, a comma-separated list of company ids for those only.
"""

from api.common.switches._env import Env, Rollout, company_rollout, in_rollout, process_env


def booking_screen_rollout(env: Env | None = None) -> Rollout:
  """The companies in the rollout: 'all' for `*`, else the listed ids (lowercased, each once)."""
  return company_rollout(process_env(env).get("BOOKING_SCREEN_COMPANY_IDS"))


def is_booking_screen_enabled(company_id: str | None, env: Env | None = None) -> bool:
  if not company_id:
    return False
  return in_rollout(booking_screen_rollout(env), company_id)
