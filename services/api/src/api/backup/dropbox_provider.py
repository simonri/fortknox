"""Dropbox as a backup destination (port of src/extensions/general/cloud-backup/lib/dropbox-provider.ts). Every path is
relative to the app's own folder, which plays the part of Drive's gnubok/ folder, and files are written over by path: no id
can go stale, so preparing the target makes no call."""

import contextlib
from urllib.parse import quote

from api.backup import dropbox_client, dropbox_oauth
from api.backup.cloud_provider import CloudGrant, CloudStorageKeys, CloudStorageProvider, CloudTarget, FileBytes, PreparedTarget, PutFileResult
from api.backup.dropbox_client import sanitize_dropbox_name
from api.backup.types import CloudConnection, CloudProviderId
from api.settings import settings


def _folder_link(company_folder_path: str) -> str:
  """The company's folder on dropbox.com. The API never says where the app folder sits, and the app's name is the
  registration's, so without DROPBOX_APP_FOLDER_NAME the link goes to Apps/, one click away: a link into the wrong folder
  reads as a lost backup."""
  base = "https://www.dropbox.com/home/Apps"
  if not settings.DROPBOX_APP_FOLDER_NAME:
    return base
  return f"{base}/{quote(settings.DROPBOX_APP_FOLDER_NAME, safe="-_.!~*'()")}{quote(company_folder_path, safe="/-_.!~*'()")}"


class DropboxProvider(CloudStorageProvider):
  id: CloudProviderId = "dropbox"
  label = "Dropbox"
  keys = CloudStorageKeys("dropbox_connection", "dropbox_last_sync", "dropbox_schedule")
  callback_path = dropbox_oauth.DROPBOX_CALLBACK_PATH

  def is_configured(self) -> bool:
    return dropbox_oauth.is_dropbox_oauth_configured()

  def build_authorization_url(self, origin: str, state: str) -> str:
    return dropbox_oauth.build_dropbox_authorization_url(dropbox_oauth.dropbox_oauth_client(origin), state)

  async def exchange_code(self, origin: str, code: str) -> CloudGrant:
    tokens = await dropbox_oauth.exchange_dropbox_code_for_tokens(dropbox_oauth.dropbox_oauth_client(origin), code)
    return CloudGrant(tokens["refresh_token"], await dropbox_oauth.fetch_dropbox_account_email(tokens["access_token"]))

  async def revoke(self, refresh_token: str, origin: str) -> None:
    # Dropbox revokes by access token. A refresh token that gives none is revoked already.
    with contextlib.suppress(Exception):
      await dropbox_oauth.revoke_dropbox_token(await self.refresh_access_token(refresh_token, origin))

  async def refresh_access_token(self, refresh_token: str, origin: str) -> str:
    return await dropbox_oauth.refresh_dropbox_access_token(dropbox_oauth.dropbox_oauth_client(origin), refresh_token)

  async def prepare_target(self, *, access_token: str, connection: CloudConnection, company_label: str) -> PreparedTarget:
    path = f"/{sanitize_dropbox_name(company_label)}"
    return PreparedTarget(CloudTarget(path, _folder_link(path)), None if connection.get("company_folder_path") == path else {"company_folder_path": path})

  async def put_file(
    self, *, access_token: str, target: CloudTarget, name: str, data: FileBytes, content_type: str, previous_id: str | None = None
  ) -> PutFileResult:
    uploaded = await dropbox_client.upload_dropbox_file(access_token, f"{target.folder_id}/{sanitize_dropbox_name(name)}", data)
    return PutFileResult(uploaded.path, uploaded.name, uploaded.size_bytes)


dropbox_provider = DropboxProvider()
