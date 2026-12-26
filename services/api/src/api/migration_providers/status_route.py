"""GET /status of the arcim-migration integration (port of src/extensions/general/arcim-migration/index.ts): the
company's connections, its SIE imports and what an earlier migration left to do, for the wizard and the connections
list. What is display only never fails the page: it is left out."""

from dataclasses import replace
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_row
from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL
from api.common.errors import error_response_from_code
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.documents import replaced_copy_underlag
from api.integrations.types import ExtensionContext
from api.migration_providers import key_use, provider_client
from api.migration_providers.connect_routes import enabled_providers
from api.migration_providers.document_import_run import document_import_run_facts, document_import_run_status, read_document_import_run
from api.migration_providers.provider_catalog import supports_underlag_import
from api.migration_providers.provider_client import ConsentRecord
from api.migration_providers.route_common import module_log, response_log
from api.migration_providers.unfinished_connect import find_unfinished_connect

_COLUMNS = "id, filename, status, accounts_count, transactions_count, company_name, fiscal_year_start, fiscal_year_end, imported_at, created_at"
_underlag_log = create_logger("extensions/arcim-migration/replaced-copy-underlag")


async def read_fortnox_topup(settings: Any, session: AsyncSession, company_id: str) -> dict[str, Any] | None:
  """readFortnoxTopup: `{consentId, enabled, lastRun}` of the nightly top-up, None when it was never chosen."""
  raise PortStub("src/extensions/general/arcim-migration/lib/fortnox-topup.ts:readFortnoxTopup")


async def count_underlag_on_replaced_copies(session: AsyncSession, company_id: str) -> int:
  """How many live verifikat lack the underlag an earlier "Hämta underlag" left on the copy a re-run migration then
  reversed (#51; lib/replaced-copy-underlag.ts). A failure answers 0, so the offer stays away instead of the page
  breaking."""
  try:
    return await replaced_copy_underlag.underlag_left_on_replaced_copies(session, UUID(company_id))
  except Exception as error:
    _underlag_log.error("replaced-copy underlag count failed", error, {"companyId": company_id})
    return 0


async def status(_request: Request, ctx: ExtensionContext) -> Response:
  """GET /status."""
  try:
    return JSONResponse(await _status(ctx))
  except Exception as error:
    module_log.error("arcim status failed", error, {"companyId": ctx.company_id})
    return error_response_from_code("PROVIDER_STATUS_FAILED", response_log, details={"reason": str(error)})


async def _status(ctx: ExtensionContext) -> dict[str, Any]:
  session, company_id = ctx.session, ctx.company_id
  # Accepted connections only, not abandoned attempts.
  consents = [c for c in await provider_client.list_consents(session, company_id) if c["status"] == 1]

  imports = f"SELECT {_COLUMNS} FROM sie_imports WHERE company_id = CAST(:c AS uuid)"
  history = await attempt(session, f"{imports} ORDER BY created_at DESC LIMIT 10", {"c": company_id})
  # The history is for display. Whether a completed import EXISTS is asked on its own: failed and replaced rows can push
  # the completed one out of the newest ten. Same predicate as the /migrate guard.
  found = await attempt(session, f"{imports} AND {SIE_IMPORT_IN_PLACE_SQL} ORDER BY created_at DESC LIMIT 1", {"c": company_id})
  latest = pg_row(found.first) if found.first else None

  counts = {}
  for table in ("customers", "suppliers", "invoices"):
    counted = await attempt(session, f"SELECT count(*) AS n FROM {table} WHERE company_id = CAST(:c AS uuid)", {"c": company_id})
    counts[table] = counted.first["n"] if counted.first else 0
  unfinished = await find_unfinished_connect(session, company_id)

  facts = await _key_use_facts(ctx, consents, latest is not None, sum(counts.values()))
  # Asked only where that run can go: a ledger import and a connection that serves underlag.
  replaced = await count_underlag_on_replaced_copies(session, company_id) if latest and any(supports_underlag_import(c["provider"]) for c in consents) else 0
  topup = await _fortnox_topup(ctx) if any(c["provider"] == "fortnox" for c in consents) else None

  def shown(consent: ConsentRecord) -> dict[str, Any]:
    row: dict[str, Any] = {key: consent.get(key) for key in ("id", "provider", "status", "companyName", "createdAt")}
    if facts is not None:
      topup_consent_id = topup["consentId"] if topup and topup["enabled"] else None
      row["keyUse"] = key_use.provider_key_use(consent["id"], replace(facts, topup_consent_id=topup_consent_id))
    return row

  return {
    "consents": [shown(c) for c in consents],
    "sieImports": [pg_row(row) for row in history.rows],
    "hasCompletedSieImport": latest is not None,
    "latestCompletedSieImport": latest,
    "unfinishedConnect": unfinished,
    "latestDocumentImport": await _latest_document_import(ctx, consents, latest),
    "underlagOnReplacedCopies": replaced,
    "fortnoxTopup": topup,
    "entityCounts": counts,
    # So the wizard offers no card the /connect gate refuses (WINT ships dark).
    "enabledProviders": [p["id"] for p in enabled_providers()],
  }


async def _key_use_facts(ctx: ExtensionContext, consents: list[ConsentRecord], has_sie_import: bool, imported: int) -> key_use.ProviderKeyUseFacts | None:
  """Whether each stored key still has work to do, so a finished migration can offer to remove it (crm#1476)."""
  if not consents:
    return None
  try:
    return await key_use.read_provider_key_use_facts(
      ctx.session, ctx.company_id, has_completed_sie_import=has_sie_import, imported_records=imported, newest_consent_id=consents[0]["id"]
    )
  except Exception as error:
    module_log.warn("provider key use unavailable", {"companyId": ctx.company_id, "error": str(error)})
    return None


async def _latest_document_import(ctx: ExtensionContext, consents: list[ConsentRecord], latest_import: dict[str, Any] | None) -> dict[str, Any] | None:
  """What the latest underlag run found, linked and left (crm#1410), and whether the server picks a silent one up again,
  on the facts its worker reads."""
  try:
    run = await read_document_import_run(ctx.settings)
  except Exception:
    return None
  return document_import_run_status(run, None, document_import_run_facts(run, consents, latest_import)) if run else None


async def _fortnox_topup(ctx: ExtensionContext) -> dict[str, Any] | None:
  try:
    return await read_fortnox_topup(ctx.settings, ctx.session, ctx.company_id)
  except Exception as error:
    module_log.warn("fortnox top-up state unavailable", {"companyId": ctx.company_id, "error": str(error)})
    return None
