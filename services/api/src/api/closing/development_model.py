"""The K3 18.7 model for internally generated intangible assets: the set_development_expenditure_model RPC (migration
20261031200701_development_expenditure_model.sql; db_objects platform, python_service; called by
src/lib/bokslut/assets/development-model.ts). Its own-development mark, set_asset_own_development, is assets'
(api.assets.service).

Stub (PLAN 4.10), needed by platform.tests.06 (tests/integrity/test_pg_development_expenditure_model.py); closing
ports it with development-model.ts (closing.api.11).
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
