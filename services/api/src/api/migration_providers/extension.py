"""Systemmigration (the arcim-migration integration): bookkeeping and registers brought over from a previous Swedish
accounting system by talking to its API (port of src/extensions/general/arcim-migration/index.ts,
import_export.api.02). Part of the core import_export module and enabled per deployment through api.integrations (PLAN
4.8).

Served by the /extensions/ext dispatcher at /extensions/ext/arcim-migration/<path>, which refuses viewers on every
write method. Bookkeeping comes in as SIE fetched from the provider, registers through its REST API. The handlers live
by group: connect_routes (connect, credentials, OAuth callback, accept, disconnect), status_route, sie_routes (preview,
sie-data, import-sie), migrate_routes (migrate, reconcile) and document_routes (the underlag import).
"""

from api.common.port_stub import port_stub_callable
from api.integrations.types import ApiRouteDefinition, Extension
from api.migration_providers import connect_routes, document_routes, migrate_routes, sie_routes, status_route

_LIB = "src/extensions/general/arcim-migration/lib"

migration_job_routes = [
  ApiRouteDefinition(method=method, path=path, handler=port_stub_callable(f"{_LIB}/migration-job-routes.ts:migrationJobRoutes"))
  for method, path in (
    ("POST", "/migration-jobs"),
    ("GET", "/migration-jobs"),
    ("POST", "/migration-jobs/run"),
    ("POST", "/migration-jobs/retry"),
    ("POST", "/migration-jobs/accept"),
  )
]
invoice_completion_routes = [
  ApiRouteDefinition(method=method, path=path, handler=port_stub_callable(f"{_LIB}/invoice-completion-routes.ts:invoiceCompletionRoutes"))
  for method, path in (("GET", "/invoice-completion"), ("POST", "/invoice-completion/retry"))
]
deduction_backfill_routes = [
  ApiRouteDefinition(method=method, path="/deduction-backfill", handler=port_stub_callable(f"{_LIB}/deduction-backfill-routes.ts:deductionBackfillRoutes"))
  for method in ("GET", "POST")
]
fortnox_topup_routes = [
  ApiRouteDefinition(method="PUT", path="/fortnox-topup", handler=port_stub_callable(f"{_LIB}/fortnox-topup-routes.ts:fortnoxTopupRoutes"), require_write=True)
]

arcim_migration_extension = Extension(
  id="arcim-migration",
  name="Systemmigration",
  version="2.0.0",
  api_routes=[
    *migration_job_routes,
    *invoice_completion_routes,
    *deduction_backfill_routes,
    *fortnox_topup_routes,
    ApiRouteDefinition(method="GET", path="/status", handler=status_route.status),
    ApiRouteDefinition(method="POST", path="/connect", handler=connect_routes.connect),
    ApiRouteDefinition(method="POST", path="/submit-token", handler=connect_routes.submit_token),
    ApiRouteDefinition(method="GET", path="/callback", handler=connect_routes.callback, skip_auth=True),
    ApiRouteDefinition(method="GET", path="/preview", handler=sie_routes.preview),
    ApiRouteDefinition(method="GET", path="/sie-data", handler=sie_routes.sie_data),
    ApiRouteDefinition(method="POST", path="/import-sie", handler=sie_routes.import_sie),
    ApiRouteDefinition(method="POST", path="/migrate", handler=migrate_routes.migrate),
    ApiRouteDefinition(method="POST", path="/reconcile", handler=migrate_routes.reconcile),
    ApiRouteDefinition(method="POST", path="/import-documents", handler=document_routes.import_documents),
    ApiRouteDefinition(method="POST", path="/accept", handler=connect_routes.accept),
    ApiRouteDefinition(method="DELETE", path="/disconnect", handler=connect_routes.disconnect),
  ],
  event_handlers=[],
)
