"""Port of src/extensions/general/cloud-backup/lib/__tests__/dropbox-provider.test.ts, plus the OAuth calls, which had no
test of their own. The uploads run through the real client."""

from typing import Any

import httpx
import pytest
from api.backup.cloud_provider import CloudGrant, CloudStorageKeys, CloudTarget, PutFileResult
from api.backup.dropbox_oauth import DropboxTokenRefreshError, revoke_dropbox_token
from api.backup.dropbox_provider import dropbox_provider
from api.backup.types import CloudConnection
from api.settings import settings
from api.tests.import_export.backup_wire import File, Wire, answer

pytestmark = pytest.mark.asyncio

ORIGIN = "https://app.example.com"
TOKEN_URL = "https://api.dropboxapi.com/oauth2/token"
APPS = "https://www.dropbox.com/home/Apps"
COMPANY = "Testbolag AB (556000-0000)"


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
  for name, value in {"DROPBOX_APP_KEY": "app-key", "DROPBOX_APP_SECRET": "app-secret", "DROPBOX_APP_FOLDER_NAME": ""}.items():
    monkeypatch.setattr(settings, name, value)
  return Wire(monkeypatch)


def connection(**changes: Any) -> CloudConnection:
  return {
    "refresh_token_encrypted": "enc",
    "account_email": "user@example.com",
    "connected_at": "2026-01-01T00:00:00.000Z",
    "root_folder_id": None,
    "company_folder_id": None,
    **changes,
  }  # type: ignore[typeddict-item]


class TestIdentity:
  async def test_owns_keys_of_its_own_so_it_never_meets_google_drives(self) -> None:
    assert dropbox_provider.keys == CloudStorageKeys("dropbox_connection", "dropbox_last_sync", "dropbox_schedule")

  async def test_has_its_own_oauth_callback(self) -> None:
    assert dropbox_provider.callback_path == "/oauth/dropbox/callback"


class TestPrepareTarget:
  async def test_the_folder_is_the_companys_path_without_a_call(self, wire: Wire) -> None:
    prepared = await dropbox_provider.prepare_target(access_token="token", connection=connection(), company_label=COMPANY)
    assert prepared.target.folder_id == f"/{COMPANY}"
    assert prepared.connection_patch == {"company_folder_path": f"/{COMPANY}"}
    assert wire.requests == []

  async def test_a_stored_path_that_matches_changes_nothing(self, wire: Wire) -> None:
    stored = connection(company_folder_path=f"/{COMPANY}")
    prepared = await dropbox_provider.prepare_target(access_token="token", connection=stored, company_label=COMPANY)
    assert prepared.connection_patch is None

  async def test_a_company_name_cannot_add_a_folder(self, wire: Wire) -> None:
    label = "Bolaget AB / Filial (556000-0000)"
    prepared = await dropbox_provider.prepare_target(access_token="token", connection=connection(), company_label=label)
    assert prepared.target.folder_id == "/Bolaget AB - Filial (556000-0000)"

  async def test_links_to_apps_when_the_app_folders_name_is_unknown(self, wire: Wire) -> None:
    prepared = await dropbox_provider.prepare_target(access_token="token", connection=connection(), company_label="Testbolag AB")
    assert prepared.target.web_view_link == APPS

  async def test_links_into_the_company_folder_when_it_is_configured(self, wire: Wire, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DROPBOX_APP_FOLDER_NAME", "Fortknox")
    prepared = await dropbox_provider.prepare_target(access_token="token", connection=connection(), company_label="Testbolag AB")
    assert prepared.target.web_view_link == f"{APPS}/Fortknox/Testbolag%20AB"


class TestPutFile:
  async def put(self, wire: Wire, name: str, data: bytes, folder: str = "/Bolag", **more: Any) -> PutFileResult:
    wire.answers(answer({"name": name, "path_display": f"{folder}/{name}", "size": len(data)}))
    target = CloudTarget(folder, APPS)
    return await dropbox_provider.put_file(access_token="token", target=target, name=name, data=File(data), content_type="application/zip", **more)

  async def test_writes_in_the_company_folder_and_answers_the_path_as_the_id(self, wire: Wire) -> None:
    result = await self.put(wire, "Arkiv 2024.zip", b"\0" * 42, "/Testbolag AB")
    assert '"path":"/Testbolag AB/Arkiv 2024.zip"' in (wire.headers("Dropbox-API-Arg")[0] or "")
    assert result == PutFileResult("/Testbolag AB/Arkiv 2024.zip", "Arkiv 2024.zip", 42)

  async def test_writes_over_by_path_whatever_the_file_was_stored_as(self, wire: Wire) -> None:
    await self.put(wire, "Grunddata.zip", b"\0" * 8, previous_id="/somewhere/else/Grunddata.zip")
    assert '"path":"/Bolag/Grunddata.zip"' in (wire.headers("Dropbox-API-Arg")[0] or "")

  async def test_keeps_a_swedish_file_name(self, wire: Wire) -> None:
    result = await self.put(wire, "LÄSMIG.txt", b"\0" * 11)
    assert '"path":"/Bolag/L\\u00c4SMIG.txt"' in (wire.headers("Dropbox-API-Arg")[0] or "")
    assert result.name == "LÄSMIG.txt"


class TestOAuth:
  async def test_a_code_becomes_a_refresh_token_and_the_accounts_email(self, wire: Wire) -> None:
    wire.answers(answer({"access_token": "at", "refresh_token": "rt", "expires_in": 14400}), answer({"email": "backup@example.com"}))
    assert await dropbox_provider.exchange_code(ORIGIN, "auth-code") == CloudGrant("rt", "backup@example.com")
    assert wire.urls() == [TOKEN_URL, "https://api.dropboxapi.com/2/users/get_current_account"]
    assert wire.form(0) == {
      "code": "auth-code",
      "grant_type": "authorization_code",
      "client_id": "app-key",
      "client_secret": "app-secret",
      "redirect_uri": f"{ORIGIN}/extensions/ext/cloud-backup/oauth/dropbox/callback",
    }
    # Dropbox refuses a call without arguments that has a body or a Content-Type.
    account = wire.requests[1]
    assert (account.method, account.content, account.headers.get("Content-Type")) == ("POST", b"", None)
    assert account.headers["Authorization"] == "Bearer at"

  async def test_an_account_without_an_email_still_has_a_label(self, wire: Wire) -> None:
    wire.answers(answer({"access_token": "at", "refresh_token": "rt"}), answer({}))
    assert (await dropbox_provider.exchange_code(ORIGIN, "code")).account_label == "unknown@dropbox"

  @pytest.mark.parametrize(
    ("answers", "message"),
    [
      ([httpx.Response(400, text="bad code")], "Dropbox token exchange failed: 400 bad code"),
      ([answer({"access_token": "at"})], "token_access_type=offline"),
      ([answer({"access_token": "at", "refresh_token": "rt"}), httpx.Response(401)], "account info: 401"),
    ],
  )
  async def test_an_exchange_that_fails_says_where(self, wire: Wire, answers: list[httpx.Response], message: str) -> None:
    wire.answers(*answers)
    with pytest.raises(RuntimeError, match=message):
      await dropbox_provider.exchange_code(ORIGIN, "code")

  async def test_refreshes_the_access_token(self, wire: Wire) -> None:
    wire.answers(answer({"access_token": "new-at", "expires_in": 14400}))
    assert await dropbox_provider.refresh_access_token("rt", ORIGIN) == "new-at"
    assert wire.form(0) == {"grant_type": "refresh_token", "refresh_token": "rt", "client_id": "app-key", "client_secret": "app-secret"}

  async def test_a_disconnected_app_is_a_dead_refresh_token(self, wire: Wire) -> None:
    wire.answers(httpx.Response(400, text='{"error": "invalid_grant"}'))
    with pytest.raises(DropboxTokenRefreshError, match="Dropbox token refresh failed: 400") as refused:
      await dropbox_provider.refresh_access_token("rt", ORIGIN)
    assert refused.value.is_invalid_grant

  async def test_revokes_with_an_access_token_made_for_it(self, wire: Wire) -> None:
    wire.answers(answer({"access_token": "short-lived"}), httpx.Response(200))
    await dropbox_provider.revoke("rt", ORIGIN)
    assert wire.urls() == [TOKEN_URL, "https://api.dropboxapi.com/2/auth/token/revoke"]
    assert wire.requests[1].headers["Authorization"] == "Bearer short-lived"

  @pytest.mark.parametrize("answers", [[httpx.Response(400, text="invalid_grant")], [answer({"access_token": "at"}), httpx.ConnectError("down")]])
  async def test_a_revoke_that_fails_never_stops_a_disconnect(self, wire: Wire, answers: list[Any]) -> None:
    wire.answers(*answers)
    await dropbox_provider.revoke("rt", ORIGIN)
    assert len(wire.requests) == len(answers)

  async def test_the_revoke_call_itself_never_raises(self, wire: Wire) -> None:
    wire.answers(httpx.ConnectError("down"))
    await revoke_dropbox_token("at")
    assert len(wire.requests) == 1
