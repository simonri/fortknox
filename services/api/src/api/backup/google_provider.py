"""Google Drive as a backup destination (src/extensions/general/cloud-backup/lib/google-provider.ts and google-oauth.ts).
Ported so far: the credentials, the consent URL and the revoke, which the routes need. The token exchange and the storage
calls are stubs (PLAN 4.10) until import_export.api.05 part 2."""

from api.auth.google_oauth import GoogleConsentRequest, GoogleOAuthClient, build_google_consent_url
from api.auth.google_revoke import revoke_google_token
from api.backup.cloud_provider import CloudGrant, CloudStorageKeys, CloudStorageProvider, CloudTarget, FileBytes, PreparedTarget, PutFileResult
from api.backup.types import CloudConnection, CloudProviderId
from api.common.port_stub import PortStub
from api.settings import settings

_SOURCE = "src/extensions/general/cloud-backup/lib/google-provider.ts"
# Only the files this app made.
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"


class GoogleDriveProvider(CloudStorageProvider):
  id: CloudProviderId = "google_drive"
  label = "Google Drive"
  keys = CloudStorageKeys("google_drive_connection", "google_drive_last_sync", "google_drive_schedule")
  callback_path = "/oauth/callback"

  def is_configured(self) -> bool:
    return bool(settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET)

  def _client(self, origin: str) -> GoogleOAuthClient:
    if not self.is_configured():
      raise RuntimeError("Google OAuth is not configured: set FORTKNOX_GOOGLE_CLIENT_ID and FORTKNOX_GOOGLE_CLIENT_SECRET")
    return GoogleOAuthClient(settings.GOOGLE_CLIENT_ID, settings.GOOGLE_CLIENT_SECRET, f"{origin}/extensions/ext/cloud-backup{self.callback_path}")

  def build_authorization_url(self, origin: str, state: str) -> str:
    return build_google_consent_url(self._client(origin), GoogleConsentRequest(f"openid email {DRIVE_SCOPE}", state, include_granted_scopes=True))

  async def exchange_code(self, origin: str, code: str) -> CloudGrant:
    raise PortStub(f"{_SOURCE}:exchangeCode")

  async def revoke(self, refresh_token: str, origin: str) -> None:
    # Google takes the token alone, without the client's credentials.
    await revoke_google_token(refresh_token)

  async def refresh_access_token(self, refresh_token: str, origin: str) -> str:
    raise PortStub(f"{_SOURCE}:refreshAccessToken")

  async def prepare_target(self, *, access_token: str, connection: CloudConnection, company_label: str) -> PreparedTarget:
    raise PortStub(f"{_SOURCE}:prepareTarget")

  async def put_file(
    self, *, access_token: str, target: CloudTarget, name: str, data: FileBytes, content_type: str, previous_id: str | None = None
  ) -> PutFileResult:
    raise PortStub(f"{_SOURCE}:putFile")


google_drive_provider = GoogleDriveProvider()
