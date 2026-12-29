"""What the backup asks of a destination (port of src/extensions/general/cloud-backup/lib/cloud-provider.ts, ported early
by import_export.api.05 part 1). perform_sync builds the same archives whatever the destination and reaches the storage
only through this; everything a provider does its own way (OAuth, folders, uploads, checksums) is behind it. A new
provider is one implementation and its line in providers.py."""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterable, Callable
from dataclasses import dataclass

from api.backup.types import CloudConnection, CloudConnectionPatch, CloudProviderId


class CloudTokenRefreshError(Exception):
  """The provider's token endpoint refused a refresh."""

  def __init__(self, provider_label: str, status: int, body: str) -> None:
    super().__init__(f"{provider_label} token refresh failed: {status} {body}")
    self.status = status
    self.body = body

  @property
  def is_invalid_grant(self) -> bool:
    """The refresh token itself is dead (revoked or expired): only a new consent helps. Google and Dropbox both say it with
    OAuth 2.0's `invalid_grant`."""
    return self.status == 400 and "invalid_grant" in self.body


class CloudScopeMissingError(Exception):
  """The grant lacks the scope the backup needs: Google's consent screen lets a person untick Drive and still approve, and
  every Drive call then answers 403. Retrying never helps, so the connection is flagged for reconnecting."""

  def __init__(self, provider_label: str, detail: str) -> None:
    super().__init__(f"{provider_label} grant lacks the storage scope: {detail}")


@dataclass(frozen=True, slots=True)
class CloudStorageKeys:
  """The three extension_data keys a provider owns for a company."""

  connection: str
  last_sync: str
  schedule: str


@dataclass(frozen=True, slots=True)
class CloudGrant:
  refresh_token: str
  account_label: str


@dataclass(frozen=True, slots=True)
class CloudTarget:
  """Where a company's archives are written."""

  folder_id: str
  """Drive: the company folder's id. Dropbox: its path."""
  web_view_link: str


@dataclass(frozen=True, slots=True)
class PreparedTarget:
  target: CloudTarget
  connection_patch: CloudConnectionPatch | None
  """The connection's fields that preparing the target changed (a folder created again in Drive), or None."""


@dataclass(frozen=True, slots=True)
class PutFileResult:
  id: str
  """A Drive file id, or the Dropbox path."""
  name: str
  size_bytes: int


type FileBytes = Callable[[], AsyncIterable[bytes]]
"""The bytes of one file, made while they are uploaded: a large archive held whole ran the backup out of memory. Each call
starts the file again from its first byte, for an upload that has to be sent over."""


class CloudStorageProvider(ABC):
  id: CloudProviderId
  label: str
  keys: CloudStorageKeys
  callback_path: str
  """The OAuth callback under the extension's root, registered with the provider: never rename one."""

  @abstractmethod
  def is_configured(self) -> bool:
    """Whether this deployment has the provider's OAuth credentials."""

  @abstractmethod
  def build_authorization_url(self, origin: str, state: str) -> str: ...

  @abstractmethod
  async def exchange_code(self, origin: str, code: str) -> CloudGrant:
    """Raises CloudScopeMissingError when less was granted than the backup needs; nothing of such a grant is stored."""

  @abstractmethod
  async def revoke(self, refresh_token: str, origin: str) -> None:
    """Best effort: a refused revoke must not stop a disconnect."""

  @abstractmethod
  async def refresh_access_token(self, refresh_token: str, origin: str) -> str:
    """Raises CloudTokenRefreshError."""

  @abstractmethod
  async def prepare_target(self, *, access_token: str, connection: CloudConnection, company_label: str) -> PreparedTarget:
    """The company's folder, named `company_label` ("Testbolag AB (556000-0000)"). Raises CloudScopeMissingError."""

  @abstractmethod
  async def put_file(
    self, *, access_token: str, target: CloudTarget, name: str, data: FileBytes, content_type: str, previous_id: str | None = None
  ) -> PutFileResult:
    """Write a file into the target over any of that name. `previous_id`: what the last sync stored it as, for a provider
    that addresses files by id. The bytes are sent as they are read, and what was stored is checked against the provider's
    own checksum: a backup corrupted in silence is worse than a failed one. Raises CloudScopeMissingError."""
