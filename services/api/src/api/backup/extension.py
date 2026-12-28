"""Molnsynkronisering (the cloud-backup integration): the company's archives in the person's own Google Drive or Dropbox
(port of src/extensions/general/cloud-backup/index.ts, import_export.api.05). Part of the core import_export module and
enabled per deployment through api.integrations (PLAN 4.8). Served by the /extensions/ext dispatcher at
/extensions/ext/cloud-backup/<path>; the handlers are in api.backup.routes."""

from api.backup import routes
from api.backup.providers import CLOUD_PROVIDERS
from api.integrations.types import ApiRouteDefinition, Extension

cloud_backup_extension = Extension(
  id="cloud-backup",
  name="Molnsynkronisering",
  version="1.1.0",
  sector="general",
  api_routes=[
    ApiRouteDefinition(method="POST", path="/connect", handler=routes.connect),
    *(ApiRouteDefinition(method="GET", path=provider.callback_path, handler=routes.callback_hop(provider), skip_auth=True) for provider in CLOUD_PROVIDERS),
    ApiRouteDefinition(method="GET", path=routes.COMPLETE_PATH, handler=routes.complete),
    ApiRouteDefinition(method="POST", path="/disconnect", handler=routes.disconnect),
    ApiRouteDefinition(method="GET", path="/status", handler=routes.status),
    ApiRouteDefinition(method="PUT", path="/schedule", handler=routes.schedule),
    ApiRouteDefinition(method="POST", path="/sync", handler=routes.sync_now),
  ],
)
