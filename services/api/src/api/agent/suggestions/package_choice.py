"""The one write of a company's choice to show or hide a package (port of the set_company_package_choice RPC)."""

from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.company_decisions import lock_decision, record_decision, recorded_actor
from api.companies.data_choices import service_account_actor_is_admin

_SWITCHABLE: Final = frozenset(
  ("bank", "customer-invoices", "supplier-invoices-and-payments", "receipts-and-documents", "expenses", "payroll", "assets", "pos-and-webshop")
)

_STORED = text("""
  SELECT cfg.id, cfg.enabled, to_jsonb(cfg) AS state FROM company_capability_config cfg
   WHERE company_id = CAST(:company AS uuid) AND capability_key = :key FOR UPDATE
""")

_STORE = text("""
  INSERT INTO company_capability_config AS cfg (company_id, capability_key, enabled, source, decided_by, decided_actor_type, decided_actor_label,
                                                decided_at, pending_operation_id)
  VALUES (CAST(:company AS uuid), :key, :enabled, :source, CAST(:decided_by AS uuid), :actor_type, :actor_label, now(), CAST(:operation AS uuid))
  ON CONFLICT (company_id, capability_key) DO UPDATE
     SET enabled = EXCLUDED.enabled, source = EXCLUDED.source, decided_by = EXCLUDED.decided_by, decided_actor_type = EXCLUDED.decided_actor_type,
         decided_actor_label = EXCLUDED.decided_actor_label, decided_at = EXCLUDED.decided_at, pending_operation_id = EXCLUDED.pending_operation_id
  RETURNING cfg.id, to_jsonb(cfg) AS state
""")


async def set_company_package_choice(
  session: AsyncSession,
  company_id: UUID | str,
  package_id: str | None,
  enabled: bool | None,
  source: str | None,
  decided_by: UUID | str | None,
  actor_type: str | None = None,
  actor_label: str | None = None,
  pending_operation_id: UUID | str | None = None,
) -> dict[str, Any]:
  """`{ok, unchanged, package_id, enabled, previous_enabled, capability_config_id, decided_at}` or `{ok: False, code}`: the row
  `package:<id>` of company_capability_config, with its audit row. Re-checks that the decider is an owner or admin of the live company. A choice
  equal to the stored one writes nothing."""
  if package_id not in _SWITCHABLE:
    return {"ok": False, "code": "PACKAGE_NOT_SWITCHABLE"}
  if enabled is None:
    raise ValueError("set_company_package_choice: p_enabled is required")
  if source not in ("company", "suggestion"):
    raise ValueError("set_company_package_choice: p_source must be company or suggestion")
  if decided_by is None or not await service_account_actor_is_admin(session, company_id, decided_by):
    return {"ok": False, "code": "PACKAGE_SWITCH_ADMIN_REQUIRED"}

  await lock_decision(session, f"company-package:{company_id}:{package_id}")
  key = {"company": str(company_id), "key": f"package:{package_id}"}
  old = (await session.execute(_STORED, key)).one_or_none()
  if old is not None and old.enabled == enabled:
    return {"ok": True, "unchanged": True, "package_id": package_id, "enabled": enabled, "capability_config_id": old.id}

  actor = recorded_actor(actor_type, actor_label)
  operation = str(pending_operation_id) if pending_operation_id else None
  new = (await session.execute(_STORE, {**key, "enabled": enabled, "source": source, "decided_by": str(decided_by), "operation": operation, **actor})).one()
  await record_decision(
    session,
    company_id,
    decided_by,
    "company_capability_config",
    old=old.state if old else None,
    new=new.state,
    description=f"Switched package {'on' if enabled else 'off'}: {package_id}",
    actor=actor,
  )
  return {
    "ok": True,
    "unchanged": False,
    "package_id": package_id,
    "enabled": enabled,
    "previous_enabled": old.enabled if old else None,
    "capability_config_id": new.id,
    "decided_at": new.state["decided_at"],
  }
