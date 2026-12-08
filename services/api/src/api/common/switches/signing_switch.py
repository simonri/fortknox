"""SIGNING_ENABLED: BankID document signing (signing requests, the /signera page and their API and MCP doors). Unset =
off. Port of src/lib/env/signing-switch.ts. `*`, `1` or `true` (any case) open every company, else the listed company
ids. SIGNING_ARSREDOVISNING_ENABLED, read the same way, also gates the årsredovisning signing within SIGNING_ENABLED."""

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


def _opens(scope: Rollout, company_id: str | None) -> bool:
  if scope == "all":
    return True
  if not company_id:
    return False
  return company_id.lower() in scope


def signing_rollout(env: Env | None = None) -> Rollout:
  return _rollout(process_env(env).get("SIGNING_ENABLED"))


def signing_enabled_for(company_id: str | None, env: Env | None = None) -> bool:
  return _opens(signing_rollout(env), company_id)


def arsredovisning_signing_enabled_for(company_id: str | None, env: Env | None = None) -> bool:
  return signing_enabled_for(company_id, env) and _opens(_rollout(process_env(env).get("SIGNING_ARSREDOVISNING_ENABLED")), company_id)
