"""BOOKING_PRECEDENT_COMPANY_IDS: a bank row with no counterparty rule leads with how the company last booked that counterparty, per company.

Port of src/lib/env/booking-precedent-switch.ts.

Unset = nobody; `*` opens it for every company, a comma-separated list of company ids for those only.
"""

from api.common.switches._env import Env, Rollout, company_rollout, in_rollout, process_env


def booking_precedent_rollout(env: Env | None = None) -> Rollout:
  """The companies in the rollout: 'all' for `*`, else the listed ids (lowercased, each once)."""
  return company_rollout(process_env(env).get("BOOKING_PRECEDENT_COMPANY_IDS"))


def is_booking_precedent_enabled(company_id: str | None, env: Env | None = None) -> bool:
  if not company_id:
    return False
  return in_rollout(booking_precedent_rollout(env), company_id)
