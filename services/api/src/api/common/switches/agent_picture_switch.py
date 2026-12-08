"""AGENT_PICTURE_COMPANY_IDS: the picture of what a connected agent gets (the Kontext view of /wiki and /api/wiki/picture), per company.

Port of src/lib/env/agent-picture-switch.ts.

Unset = nobody; `*` opens it for every company, a comma-separated list of company ids for those only.
"""

from api.common.switches._env import Env, Rollout, company_rollout, in_rollout, process_env


def agent_picture_rollout(env: Env | None = None) -> Rollout:
  """The companies in the rollout: 'all' for `*`, else the listed ids (lowercased, each once)."""
  return company_rollout(process_env(env).get("AGENT_PICTURE_COMPANY_IDS"))


def is_agent_picture_enabled(company_id: str | None, env: Env | None = None) -> bool:
  if not company_id:
    return False
  return in_rollout(agent_picture_rollout(env), company_id)
