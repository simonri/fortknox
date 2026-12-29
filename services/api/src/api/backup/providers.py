"""The cloud backup destinations (port of src/extensions/general/cloud-backup/lib/provider-registry.ts). Google Drive
first: the order is the page's and the cron's."""

from typing import Final

from starlette.requests import Request

from api.backup.cloud_provider import CloudStorageKeys, CloudStorageProvider
from api.backup.dropbox_provider import dropbox_provider
from api.backup.google_provider import google_drive_provider
from api.backup.types import CloudProviderId

__all__ = ["CLOUD_PROVIDERS", "DEFAULT_PROVIDER_ID", "CloudStorageKeys", "CloudStorageProvider", "get_provider", "provider_from_request"]

CLOUD_PROVIDERS: Final[tuple[CloudStorageProvider, ...]] = (google_drive_provider, dropbox_provider)

DEFAULT_PROVIDER_ID: CloudProviderId = "google_drive"


def get_provider(provider_id: str | None) -> CloudStorageProvider | None:
  """getProvider: by id. None names Google Drive, as links from before Dropbox did."""
  return next((p for p in CLOUD_PROVIDERS if p.id == (provider_id or DEFAULT_PROVIDER_ID)), None)


def provider_from_request(request: Request) -> CloudStorageProvider | None:
  """providerFromRequest: the provider `?provider=` names."""
  return get_provider(request.query_params.get("provider"))
