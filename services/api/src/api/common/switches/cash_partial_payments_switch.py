"""CASH_PARTIAL_PAYMENTS_ENABLED: kontantmetoden part payments of a never-booked customer invoice, booked pro rata per installment.

Port of src/lib/env/cash-partial-payments-switch.ts. On for `1` or `true`, any case, trimmed."""

from api.common.switches._env import Env, process_env
from api.common.zod import js_trim


def cash_partial_payments_enabled(env: Env | None = None) -> bool:
  raw = process_env(env).get("CASH_PARTIAL_PAYMENTS_ENABLED")
  value = js_trim(raw).lower() if raw is not None else None
  return value in ("1", "true")
