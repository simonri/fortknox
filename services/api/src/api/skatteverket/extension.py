"""The Skatteverket integration (src/extensions/general/skatteverket/index.ts): momsdeklaration, arbetsgivardeklaration and the
skattekonto. Served by the /extensions/ext dispatcher at /extensions/ext/skatteverket/<path>, which answers 503 while
SKATTEVERKET_ENABLED is off and refuses viewers on every write method unless the route says viewer_may.

`services` is how core reaches it (api.integrations.registry), under the names of the TS contracts:
api.integrations.skatteverket (declaration-status.ts, extension-actions.ts and ombud-access.ts) and
src/lib/pending-operations/skatteverket-commit.ts."""

from api.integrations.skatteverket import (
  FETCH_VAT_DECLARATION_STATUS_SERVICE,
  GET_OMBUD_APPOINTMENT_SERVICE,
  HAS_OMBUD_READ_ACCESS_SERVICE,
  IS_OMBUD_ENABLED_SERVICE,
  PREVIEW_SKATTEKONTO_SYNC_SERVICE,
  SYNC_SKATTEKONTO_NOW_SERVICE,
  VALIDATE_AGI_UPPGIFT_SERVICE,
)
from api.integrations.types import ApiRouteDefinition, Extension
from api.skatteverket import agi_routes as agi
from api.skatteverket import connect_routes as connect
from api.skatteverket import declaration_routes as declaration
from api.skatteverket import skattekonto_routes as skattekonto
from api.skatteverket import system_connection_routes as system_connection
from api.skatteverket.commit_services import commit_book_skattekonto_rows, commit_submit_agi, commit_submit_vat_declaration
from api.skatteverket.core_actions import preview_skattekonto_sync, sync_skattekonto_now, validate_agi_uppgift
from api.skatteverket.declaration_status import fetch_vat_declaration_status
from api.skatteverket.oauth_callback import oauth_callback
from api.skatteverket.resolve_auth import has_ombud_read_access
from api.skatteverket.route_support import skv_route

skatteverket_extension = Extension(
  id="skatteverket",
  name="Skatteverket Integration",
  version="1.0.0",
  api_routes=[
    ApiRouteDefinition("GET", "/authorize", connect.authorize),
    # The browser comes back from Skatteverket here; oauth_callback binds it to the flow's initiator itself.
    ApiRouteDefinition("GET", "/callback", oauth_callback, skip_auth=True),
    ApiRouteDefinition("GET", "/status", connect.connection_status),
    # The caller's own token only: anyone may always take their own access away.
    ApiRouteDefinition("POST", "/disconnect", connect.disconnect, viewer_may=True),
    ApiRouteDefinition("GET", "/system-connection", system_connection.show_connection),
    ApiRouteDefinition("POST", "/system-connection/verify", skv_route(system_connection.verify_connection, paid=True, write_role=True)),
    ApiRouteDefinition("POST", "/system-connection/deeplink", skv_route(system_connection.create_deep_link, paid=True, write_role=True)),
    ApiRouteDefinition("DELETE", "/system-connection", skv_route(system_connection.revoke_connection, write_role=True)),
    # A dry run at Skatteverket: files and saves nothing.
    ApiRouteDefinition("POST", "/declaration/validate", skv_route(declaration.validate_declaration, paid=True), viewer_may=True),
    ApiRouteDefinition("POST", "/declaration/draft", skv_route(declaration.save_draft, paid=True, write_role=True)),
    ApiRouteDefinition("GET", "/declaration/draft", skv_route(declaration.read_draft)),
    ApiRouteDefinition("DELETE", "/declaration/draft", skv_route(declaration.delete_draft, write_role=True)),
    ApiRouteDefinition("PUT", "/declaration/lock", skv_route(declaration.lock_draft, paid=True, write_role=True)),
    ApiRouteDefinition("DELETE", "/declaration/lock", skv_route(declaration.unlock_draft, write_role=True)),
    ApiRouteDefinition("GET", "/declaration/signing", declaration.awaiting_signature),
    ApiRouteDefinition("POST", "/declaration/submit", skv_route(declaration.submit_declaration, paid=True, write_role=True)),
    ApiRouteDefinition("GET", "/declaration/submitted", skv_route(declaration.submitted_declaration)),
    ApiRouteDefinition("GET", "/declaration/decided", skv_route(declaration.decided_declaration)),
    ApiRouteDefinition("POST", "/agi/submit", skv_route(agi.submit_underlag, paid=True, write_role=True)),
    ApiRouteDefinition("POST", "/agi/send-for-signing", skv_route(agi.send_for_signing, paid=True, write_role=True)),
    ApiRouteDefinition("POST", "/agi/granskningsunderlag", skv_route(agi.create_signing_link, write_role=True)),
    ApiRouteDefinition("GET", "/agi/kvittenser", skv_route(agi.fetch_kvittenser)),
    ApiRouteDefinition("POST", "/agi/lasUpp", skv_route(agi.unlock_period, write_role=True)),
    ApiRouteDefinition("GET", "/agi/status", agi.submission_status),
    ApiRouteDefinition("GET", "/skattekonto/saldo", skattekonto.saldo),
    ApiRouteDefinition("GET", "/skattekonto/transaktioner", skattekonto.list_transactions),
    ApiRouteDefinition("POST", "/skattekonto/sync", skv_route(skattekonto.sync, paid=True)),
    ApiRouteDefinition("POST", "/skattekonto/transaktioner/bokfor-batch", skv_route(skattekonto.book_batch)),
    ApiRouteDefinition("POST", "/skattekonto/transaktioner/:id/bokfor", skv_route(skattekonto.book_transaction)),
    ApiRouteDefinition("GET", "/skattekonto/transaktioner/:id/match-candidates", skv_route(skattekonto.match_candidates)),
    # Reads only: linking is POST /:id/match.
    ApiRouteDefinition("POST", "/skattekonto/transaktioner/group-match-candidates", skv_route(skattekonto.group_match_candidates), viewer_may=True),
    ApiRouteDefinition("POST", "/skattekonto/transaktioner/:id/match", skv_route(skattekonto.match_transaction)),
    ApiRouteDefinition("PATCH", "/skattekonto/transaktioner/:id/ignore", skattekonto.ignore_transaction),
  ],
  services={
    "commitSubmitVatDeclaration": commit_submit_vat_declaration,
    "commitSubmitAgi": commit_submit_agi,
    "commitBookSkattekontoRows": commit_book_skattekonto_rows,
    FETCH_VAT_DECLARATION_STATUS_SERVICE: fetch_vat_declaration_status,
    VALIDATE_AGI_UPPGIFT_SERVICE: validate_agi_uppgift,
    SYNC_SKATTEKONTO_NOW_SERVICE: sync_skattekonto_now,
    PREVIEW_SKATTEKONTO_SYNC_SERVICE: preview_skattekonto_sync,
    IS_OMBUD_ENABLED_SERVICE: system_connection.is_ombud_enabled,
    HAS_OMBUD_READ_ACCESS_SERVICE: has_ombud_read_access,
    GET_OMBUD_APPOINTMENT_SERVICE: system_connection.get_ombud_appointment,
  },
)
