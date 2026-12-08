"""COUNTERPARTY_SETOFF_ENABLED: kvittning of a customer invoice against a supplier invoice of the same counterparty.

Port of src/lib/env/counterparty-setoff-switch.ts. On for `1` or `true`, any case, trimmed."""

from api.common.switches._env import Env, process_env
from api.common.zod import js_trim


def counterparty_setoff_enabled(env: Env | None = None) -> bool:
  raw = process_env(env).get("COUNTERPARTY_SETOFF_ENABLED")
  value = js_trim(raw).lower() if raw is not None else None
  return value in ("1", "true")
