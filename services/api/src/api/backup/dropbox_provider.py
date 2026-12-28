"""Dropbox as a backup destination (src/extensions/general/cloud-backup/lib/dropbox-provider.ts and dropbox-oauth.ts).
Ported so far: the credentials and the consent URL, which the routes need. The other calls are stubs (PLAN 4.10) until
import_export.api.05 part 2."""

from urllib.parse import urlencode

from api.backup.cloud_provider import CloudGrant, CloudStorageKeys, CloudStorageProvider, CloudTarget, FileBytes, PreparedTarget, PutFileResult
from api.backup.types import CloudConnection, CloudProviderId
from api.common.port_stub import PortStub
from api.settings import settings

_SOURCE = "src/extensions/general/cloud-backup/lib/dropbox-provider.ts"
AUTH_ENDPOINT = "https://www.dropbox.com/oauth2/authorize"
# Writing and reading the app's own folder, and the account's name for the page.
SCOPES = ("files.content.write", "files.content.read", "account_info.read")


class DropboxProvider(CloudStorageProvider):
  id: CloudProviderId = "dropbox"
  label = "Dropbox"
  keys = CloudStorageKeys("dropbox_connection", "dropbox_last_sync", "dropbox_schedule")
  callback_path = "/oauth/dropbox/callback"

  def is_configured(self) -> bool:
    return bool(settings.DROPBOX_APP_KEY and settings.DROPBOX_APP_SECRET)

  def redirect_uri(self, origin: str) -> str:
    return f"{origin}/extensions/ext/cloud-backup{self.callback_path}"

  def build_authorization_url(self, origin: str, state: str) -> str:
    if not self.is_configured():
      raise RuntimeError("Dropbox OAuth is not configured: set FORTKNOX_DROPBOX_APP_KEY and FORTKNOX_DROPBOX_APP_SECRET")
    params = {
      "client_id": settings.DROPBOX_APP_KEY,
      "redirect_uri": self.redirect_uri(origin),
      "response_type": "code",
      # Without it there is no refresh token, and the nightly backup dies within hours.
      "token_access_type": "offline",
      "scope": " ".join(SCOPES),
      # A reconnect gets a new refresh token too, as Google's prompt=consent.
      "force_reapprove": "true",
      "state": state,
    }
    return f"{AUTH_ENDPOINT}?{urlencode(params)}"

  async def exchange_code(self, origin: str, code: str) -> CloudGrant:
    raise PortStub(f"{_SOURCE}:exchangeCode")

  async def revoke(self, refresh_token: str, origin: str) -> None:
    raise PortStub(f"{_SOURCE}:revoke")

  async def refresh_access_token(self, refresh_token: str, origin: str) -> str:
    raise PortStub(f"{_SOURCE}:refreshAccessToken")

  async def prepare_target(self, *, access_token: str, connection: CloudConnection, company_label: str) -> PreparedTarget:
    raise PortStub(f"{_SOURCE}:prepareTarget")

  async def put_file(
    self, *, access_token: str, target: CloudTarget, name: str, data: FileBytes, content_type: str, previous_id: str | None = None
  ) -> PutFileResult:
    raise PortStub(f"{_SOURCE}:putFile")


dropbox_provider = DropboxProvider()
