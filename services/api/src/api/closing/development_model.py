"""The K3 18.7 model for internally generated intangible assets and the own-development mark: the
set_development_expenditure_model and set_asset_own_development RPCs (migration
20261031200701_development_expenditure_model.sql; db_objects: platform and assets, python_service; called by
src/lib/bokslut/assets/development-model.ts and asset-service.ts).

Stubs (PLAN 4.10), needed by platform.tests.06 (tests/integrity/test_pg_development_expenditure_model.py); closing
ports them with development-model.ts (closing.api.11) and asset-service.ts (closing.api.04).
"""

from typing import Any
from uuid import UUID

from api.common.port_stub import PortStub


async def set_development_expenditure_model(
  session: Any, company_id: UUID, model: str, user_id: UUID | None = None, actor_type: str | None = None, actor_label: str | None = None
) -> str:
  """Set companies.development_expenditure_model ('capitalise' or 'expense') and answer it. A signed-in caller (the
  session's user context) must be an owner or admin of the company (42501 otherwise); a service-role door names the
  acting user, actor type and label, which the kept audit_development_expenditure_model trigger records. Refuses an
  unknown model (22023), a missing company (P0002) and a company with no open K3 year (PT409
  DEVELOPMENT_MODEL_REFUSED): the fiscal years' own frameworks decide, not the company column."""
  raise PortStub("supabase/migrations/20261031200701_development_expenditure_model.sql:set_development_expenditure_model")


async def set_asset_own_development(
  session: Any,
  company_id: UUID,
  asset_id: UUID,
  own: bool,
  user_id: UUID | None = None,
  actor_type: str | None = None,
  actor_label: str | None = None,
) -> bool:
  """Set assets.own_development and answer it. A signed-in caller must be able to write the company (42501 for a
  viewer). Refuses a missing asset (P0002 ASSET_NOT_FOUND), an asset off 1010-1019 (23514 OWN_DEVELOPMENT_ACCOUNT) and a
  mark under the kostnadsföringsmodell or on an asset acquired outside a K3 year (23514
  OWN_DEVELOPMENT_NOT_CAPITALISED). The kept audit_asset_own_development trigger records who changed it."""
  raise PortStub("supabase/migrations/20261031200701_development_expenditure_model.sql:set_asset_own_development")
