"""The Bolaget rollout (BOLAGET_COMPANY_IDS) for commitments and holdings: the Avtal och åtaganden page, its session,
v1 and MCP doors. Port of src/lib/env/commitments-switch.ts."""

from api.common.switches._env import Env, Rollout, company_rollout, in_rollout, process_env


def commitments_rollout(env: Env | None = None) -> Rollout:
  return company_rollout(process_env(env).get("BOLAGET_COMPANY_IDS"))


def commitments_enabled_for(company_id: str | None, env: Env | None = None) -> bool:
  if not company_id:
    return False
  return in_rollout(commitments_rollout(env), company_id)


def commitments_rollout_configured(env: Env | None = None) -> bool:
  rollout = commitments_rollout(env)
  return rollout == "all" or len(rollout) > 0
