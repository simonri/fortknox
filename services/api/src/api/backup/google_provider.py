"""Google Drive as a backup destination (port of src/extensions/general/cloud-backup/lib/google-provider.ts): the
google_oauth and google_drive clients behind the provider contract. The extension_data keys keep their first names, which
every connected company has records under."""

from api.backup import google_drive, google_oauth
from api.backup.cloud_provider import (
  CloudGrant,
  CloudScopeMissingError,
  CloudStorageKeys,
  CloudStorageProvider,
  CloudTarget,
  FileBytes,
  PreparedTarget,
  PutFileResult,
)
from api.backup.folder_names import ROOT_FOLDER_NAME
from api.backup.google_drive import DriveFileGoneError
from api.backup.types import CloudConnection, CloudProviderId


async def _unless_trashed(access_token: str, folder_id: str | None) -> str | None:
  """The stored folder id while it still takes files."""
  if not folder_id:
    return None
  meta = await google_drive.get_file_meta(access_token, folder_id)
  return folder_id if meta and not meta.trashed else None


class GoogleDriveProvider(CloudStorageProvider):
  id: CloudProviderId = "google_drive"
  label = "Google Drive"
  keys = CloudStorageKeys("google_drive_connection", "google_drive_last_sync", "google_drive_schedule")
  callback_path = google_oauth.GOOGLE_CALLBACK_PATH

  def is_configured(self) -> bool:
    return google_oauth.is_google_oauth_configured()

  def build_authorization_url(self, origin: str, state: str) -> str:
    return google_oauth.build_authorization_url(google_oauth.google_oauth_client(origin), state)

  async def exchange_code(self, origin: str, code: str) -> CloudGrant:
    """A grant without the Drive box ticked is refused, and deliberately not revoked: that would end the Google account's grant
    for this whole client, and with it a working backup of another company on the same account."""
    tokens = await google_oauth.exchange_code_for_tokens(google_oauth.google_oauth_client(origin), code)
    if google_oauth.lacks_drive_scope(tokens.get("scope")):
      raise CloudScopeMissingError("Google Drive", f"granted: {tokens.get('scope')}")
    return CloudGrant(tokens["refresh_token"], await google_oauth.fetch_user_email(tokens["access_token"]))

  async def revoke(self, refresh_token: str, origin: str) -> None:
    # Google takes the token alone, without the client's credentials.
    await google_oauth.revoke_token(refresh_token)

  async def refresh_access_token(self, refresh_token: str, origin: str) -> str:
    return await google_oauth.refresh_access_token(google_oauth.google_oauth_client(origin), refresh_token)

  async def prepare_target(self, *, access_token: str, connection: CloudConnection, company_label: str) -> PreparedTarget:
    """The gnubok/<company>/ folders, made again when the person trashed them. `trashed` is inherited from the parents, so
    checking the company's folder covers the root, which is checked only when the company's has to be made."""
    stored_root, stored_company = connection.get("root_folder_id"), connection.get("company_folder_id")
    root_id = stored_root
    company_id = await _unless_trashed(access_token, stored_company)
    if not company_id:
      root_id = await _unless_trashed(access_token, stored_root)
    if not root_id:
      root_id = (await google_drive.ensure_folder(access_token, ROOT_FOLDER_NAME, None)).id
    if not company_id:
      company_id = (await google_drive.ensure_folder(access_token, company_label, root_id)).id
    changed = (root_id, company_id) != (stored_root, stored_company)
    return PreparedTarget(
      CloudTarget(company_id, f"https://drive.google.com/drive/folders/{company_id}"),
      {"root_folder_id": root_id, "company_folder_id": company_id} if changed else None,
    )

  async def put_file(
    self, *, access_token: str, target: CloudTarget, name: str, data: FileBytes, content_type: str, previous_id: str | None = None
  ) -> PutFileResult:
    """In place when the file's id is known, new when it is not or the person deleted the file."""
    uploaded = None
    if previous_id:
      try:
        uploaded = await google_drive.update_file(access_token, previous_id, data, content_type)
      except DriveFileGoneError:
        uploaded = None
    if uploaded is None:
      uploaded = await google_drive.upload_file(access_token, target.folder_id, name, data, content_type)
    return PutFileResult(uploaded.id, uploaded.name, uploaded.size_bytes)


google_drive_provider = GoogleDriveProvider()
