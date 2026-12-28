"""The cloud backup records (port of src/extensions/general/cloud-backup/types.ts): JSON values in extension_data under
extension_id 'cloud-backup', so they are dicts with Accounted's keys. Each provider owns three keys (connection, last
sync, schedule) per company, and the providers' schedules run independently."""

from typing import Literal, NotRequired, TypedDict

type CloudProviderId = Literal["google_drive", "dropbox"]
# token_revoked: the provider refused the refresh token. missing_scope: the person left the storage box unticked on
# Google's consent screen. A record flagged before the field existed carries none, and reads as token_revoked.
type CloudReauthReason = Literal["token_revoked", "missing_scope"]


class CloudConnection(TypedDict):
  refresh_token_encrypted: str
  account_email: str
  connected_at: str
  # Google Drive: the top-level folder's id, and the company folder's.
  root_folder_id: str | None
  company_folder_id: str | None
  # Dropbox: the company folder's path in the app folder.
  company_folder_path: NotRequired[str | None]
  # needs_reauth: retrying can never succeed, so the cron skips the connection and the page asks to reconnect.
  status: NotRequired[Literal["active", "needs_reauth"]]
  needs_reauth_at: NotRequired[str]
  needs_reauth_reason: NotRequired[CloudReauthReason]


class CloudConnectionPatch(TypedDict, total=False):
  """What preparing the target changed in the connection."""

  root_folder_id: str
  company_folder_id: str
  company_folder_path: str


class CloudFileState(TypedDict):
  """One file in the company's backup folder, updated in place."""

  kind: Literal["period", "base", "readme"]
  period_id: NotRequired[str]
  file_id: str
  file_name: str
  size_bytes: int
  # The file is uploaded again only when this differs.
  fingerprint: str
  # Of the uploaded bytes: lets the person prove the file in their storage is the one produced here.
  sha256: str
  included_documents: bool
  uploaded_at: str


class CloudLastSync(TypedDict):
  at: str
  folder_id: str
  web_view_link: NotRequired[str]
  account_email: NotRequired[str]
  files: NotRequired[list[CloudFileState]]
  total_size_bytes: NotRequired[int]
  # The single-zip layout of older records.
  file_id: NotRequired[str]
  file_name: NotRequired[str]
  file_size_bytes: NotRequired[int]
  included_documents: NotRequired[bool]
  sha256: NotRequired[str]


class CloudSchedule(TypedDict):
  enabled: bool
  # The hour in UTC, from before hour_local; still written for old readers.
  hour_utc: int
  # The hour on the clock in Stockholm, which stays put across daylight saving.
  hour_local: NotRequired[int]
  enabled_at: NotRequired[str | None]
  last_auto_sync_at: str | None
  last_auto_sync_status: Literal["success", "error"] | None
  last_auto_sync_error: str | None
  consecutive_failures: NotRequired[int]
  # The last failure mail, which the next one waits a week from.
  last_alert_at: NotRequired[str | None]
  # The run claim (api.backup.run_claim): when a run started working on this destination, and whose run.
  sync_started_at: NotRequired[str | None]
  sync_started_by: NotRequired[Literal["cron", "manual"] | None]
  # When the cron last ran out of time on this destination. Sends it to the back of the next run's queue.
  deferred_at: NotRequired[str | None]
  # Due runs in a row that ended before reaching this destination.
  left_over_runs: NotRequired[int]
  # When the cron last found the claim abandoned and counted the run as failed.
  interrupted_at: NotRequired[str | None]


class CloudProviderStatus(TypedDict):
  provider: CloudProviderId
  configured: bool
  connected: bool
  needs_reauth: bool
  reauth_reason: CloudReauthReason | None
  account_email: str | None
  connected_at: str | None
  last_sync: CloudLastSync | None
  schedule: CloudSchedule | None


class CloudBackupStatus(TypedDict):
  """What the page gets. The top-level fields describe Google Drive, for clients from before `providers`."""

  providers: list[CloudProviderStatus]
  connected: bool
  needs_reauth: bool
  account_email: str | None
  connected_at: str | None
  last_sync: CloudLastSync | None
  schedule: CloudSchedule | None
