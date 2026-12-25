"""The cloud backup destinations (port of src/extensions/general/cloud-backup/lib/provider-registry.ts, and of the
identity part of cloud-provider.ts; the providers' storage and OAuth calls come with import_export.api.05). Google Drive
first: the order is the page's and the cron's."""

from collections.abc import Callable
from dataclasses import dataclass

from api.backup.types import CloudProviderId
from api.settings import settings


@dataclass(frozen=True, slots=True)
class CloudStorageKeys:
  """The three extension_data keys a provider owns for a company."""

  connection: str
  last_sync: str
  schedule: str


@dataclass(frozen=True, slots=True)
class CloudStorageProvider:
  id: CloudProviderId
  label: str
  keys: CloudStorageKeys
  # Whether this deployment has the provider's OAuth credentials.
  is_configured: Callable[[], bool]


def _keys(provider: CloudProviderId) -> CloudStorageKeys:
  return CloudStorageKeys(f"{provider}_connection", f"{provider}_last_sync", f"{provider}_schedule")


CLOUD_PROVIDERS = (
  CloudStorageProvider("google_drive", "Google Drive", _keys("google_drive"), lambda: bool(settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET)),
  CloudStorageProvider("dropbox", "Dropbox", _keys("dropbox"), lambda: bool(settings.DROPBOX_APP_KEY and settings.DROPBOX_APP_SECRET)),
)

DEFAULT_PROVIDER_ID: CloudProviderId = "google_drive"


def get_provider(provider_id: str | None) -> CloudStorageProvider | None:
  """getProvider: by id. None names Google Drive, as links from before Dropbox did."""
  return next((p for p in CLOUD_PROVIDERS if p.id == (provider_id or DEFAULT_PROVIDER_ID)), None)
