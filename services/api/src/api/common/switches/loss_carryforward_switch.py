"""BOLAGET_COMPANY_IDS, here the register of prior years' tax losses (underskottsregistret, IL 40 kap.). Port of
src/lib/env/loss-carryforward-switch.ts. `*`, `1` or `true` (any case) open every company."""

from api.common.switches._env import Env, Rollout, company_ids, process_env
from api.common.zod import js_trim


def _rollout(raw: str | None) -> Rollout:
  value = js_trim(raw) if raw is not None else ""
  if not value:
    return []
  lower = value.lower()
  if lower in ("1", "true", "*"):
    return "all"
  return company_ids(lower)


def loss_carryforward_rollout(env: Env | None = None) -> Rollout:
  return _rollout(process_env(env).get("BOLAGET_COMPANY_IDS"))


def loss_carryforward_enabled_for(company_id: str | None, env: Env | None = None) -> bool:
  scope = loss_carryforward_rollout(env)
  if scope == "all":
    return True
  if not company_id:
    return False
  return company_id.lower() in scope


def loss_carryforward_discoverable(env: Env | None = None) -> bool:
  scope = loss_carryforward_rollout(env)
  return scope == "all" or len(scope) > 0
