"""COMPANY_QUESTIONS_COMPANY_IDS: the question list (company_questions), its page, routes, MCP doors and briefing part, per company.

Port of src/lib/env/company-questions-switch.ts.

Unset = nobody; `*` opens it for every company, a comma-separated list of company ids for those only.
"""

from api.common.switches._env import Env, Rollout, company_rollout, in_rollout, process_env


def company_questions_rollout(env: Env | None = None) -> Rollout:
  """The companies in the rollout: 'all' for `*`, else the listed ids (lowercased, each once)."""
  return company_rollout(process_env(env).get("COMPANY_QUESTIONS_COMPANY_IDS"))


def is_company_questions_enabled(company_id: str | None, env: Env | None = None) -> bool:
  if not company_id:
    return False
  return in_rollout(company_questions_rollout(env), company_id)
