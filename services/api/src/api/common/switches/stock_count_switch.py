"""BOLAGET_COMPANY_IDS, here the year-end stock count (inventeringslista, LIV 1955:257): its page under bokslut, its
routes and its MCP tools. Port of src/lib/env/stock-count-switch.ts."""

from api.common.switches._env import Env, Rollout, company_rollout, in_rollout, process_env


def stock_count_rollout(env: Env | None = None) -> Rollout:
  return company_rollout(process_env(env).get("BOLAGET_COMPANY_IDS"))


def stock_count_configured(env: Env | None = None) -> bool:
  rollout = stock_count_rollout(env)
  return rollout == "all" or len(rollout) > 0


def stock_count_enabled_for(company_id: str | None, env: Env | None = None) -> bool:
  if not company_id:
    return False
  return in_rollout(stock_count_rollout(env), company_id)
