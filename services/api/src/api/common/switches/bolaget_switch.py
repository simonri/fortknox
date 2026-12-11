"""BOLAGET_COMPANY_IDS: the Bolaget registers (aktiebok, roles over time, firmateckning, verkliga huvudmän) and their
pages, API and MCP doors. Port of src/lib/env/bolaget-switch.ts.

Unset = nobody; `*` opens it for every company, a comma-separated list of company ids for those only. Every Bolaget
wave reads this one variable. BOLAGET_REGISTERS_COMPANY_IDS, read the same way, opens the registers alone for the
companies it names; a company in either list has the registers. Switching off hides the surfaces: the aktiebok is a
statutory register (ABL 5:3), nothing written is deleted or changed.
"""

from api.common.switches._env import Env, Rollout, company_rollout, in_rollout, process_env


def bolaget_rollout(env: Env | None = None) -> Rollout:
  """The companies in the rollout: 'all' for `*`, else the listed ids (lowercased, each once)."""
  return company_rollout(process_env(env).get("BOLAGET_COMPANY_IDS"))


def bolaget_registers_rollout(env: Env | None = None) -> Rollout:
  """The companies that have the registers alone (BOLAGET_REGISTERS_COMPANY_IDS), read like the rollout."""
  return company_rollout(process_env(env).get("BOLAGET_REGISTERS_COMPANY_IDS"))


def is_bolaget_enabled(company_id: str | None, env: Env | None = None) -> bool:
  if not company_id:
    return False
  return in_rollout(bolaget_rollout(env), company_id)


def is_bolaget_registers_enabled(company_id: str | None, env: Env | None = None) -> bool:
  """Whether the registers are switched on for this company: by the registers' own list or by the whole rollout."""
  if not company_id:
    return False
  return in_rollout(bolaget_registers_rollout(env), company_id) or in_rollout(bolaget_rollout(env), company_id)


def bolaget_registers_configured(env: Env | None = None) -> bool:
  """Whether either list names any company: the register operations exist only then."""

  def named(rollout: Rollout) -> bool:
    return rollout == "all" or len(rollout) > 0

  return named(bolaget_registers_rollout(env)) or named(bolaget_rollout(env))
