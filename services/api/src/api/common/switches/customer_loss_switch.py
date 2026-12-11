"""CUSTOMER_LOSS_ENABLED: the kundförlust menu, route and operation, and every new write to the written_off status.

Port of src/lib/env/customer-loss-switch.ts. On for `1` or `true`, any case, trimmed."""

from api.common.switches._env import Env, process_env
from api.common.zod import js_trim


def customer_loss_enabled(env: Env | None = None) -> bool:
  raw = process_env(env).get("CUSTOMER_LOSS_ENABLED")
  value = js_trim(raw).lower() if raw is not None else None
  return value in ("1", "true")
