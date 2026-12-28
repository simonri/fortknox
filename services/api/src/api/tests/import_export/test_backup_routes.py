"""Port of src/extensions/general/cloud-backup/__tests__/provider-routes.test.ts, schedule-route.test.ts and
sync-route.test.ts: the cloud backup's routes on real extension_data rows. The provider's own calls and the sync are
stand-ins. The redirect URIs are the web app's pages, not the API's routes."""

import dataclasses
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
import pytest_asyncio
from api.backup import jobs, routes, sync
from api.backup.cloud_provider import CloudGrant, CloudScopeMissingError
from api.backup.crypto import create_oauth_state, decrypt_token, encrypt_token, verify_oauth_state
from api.backup.dropbox_provider import dropbox_provider
from api.backup.extension import cloud_backup_extension
from api.backup.google_provider import google_drive_provider
from api.backup.schedule import is_schedule_due, iso
from api.backup.sync import SyncDone, SyncFailed
from api.integrations.context_factory import create_extension_context
from api.integrations.types import ApiRouteDefinition
from api.migration_providers import connect_routes
from api.models.user import User
from api.settings import settings
from api.tests.import_export.arcim import Fakes, LogSpy, json_of, make_request
from api.tests.import_export.backup_records import SCHEDULE, Records, move_versions
from api.tests.tenancy.conftest import make_company
from api.worker import broker
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

pytestmark = pytest.mark.asyncio

APP = "https://app.example.se"
BRAND = "https://byra.example.se"
ROOT = "/extensions/ext/cloud-backup"
DONE = SyncDone({"at": "2026-07-12T12:30:00Z", "folder_id": "folder-1"}, "https://drive.google.com/drive/folders/folder-1", 1, 2)


def route(method: str, path: str) -> ApiRouteDefinition:
  [found] = [own for own in cloud_backup_extension.api_routes or () if (own.method, own.path) == (method, path)]
  return found


def connection(**over: Any) -> dict[str, Any]:
  stored = {"refresh_token_encrypted": encrypt_token("rt"), "account_email": "user@example.com", "connected_at": "2026-01-01T00:00:00.000Z"}
  return {**stored, "root_folder_id": None, "company_folder_id": None, **over}


def query(url: str) -> dict[str, str]:
  return {name: value for name, [value] in parse_qs(urlsplit(url).query).items()}


class Backup:
  def __init__(self, records: Records, ctx: Any, log: LogSpy, fakes: Fakes) -> None:
    self.records, self.ctx, self.log, self.fakes = records, ctx, log, fakes
    self.jobs: list[tuple[Any, ...]] = []

  async def call(self, method: str, path: str, *, host: str = APP, body: Any = None, headers: dict[str, str] | None = None, **params: str) -> Response:
    request = make_request(f"{host}{ROOT}{path}", method=method, params=params, body=body, headers=headers)
    own = route(method, path)
    return await own.handler(request, None if own.skip_auth else self.ctx)

  def state(self, origin: str | None = None, user_id: str | None = None) -> str:
    return create_oauth_state(user_id or self.ctx.user_id, self.ctx.company_id, origin)

  async def complete(self, **params: str) -> str:
    """Where /oauth/complete sends the browser."""
    answer = await self.call("GET", "/oauth/complete", host=BRAND, **params)
    assert answer.status_code == 307
    return answer.headers["location"]

  async def status(self) -> dict[str, Any]:
    return json_of(await self.call("GET", "/status"))["data"]


@pytest_asyncio.fixture
async def backup(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Backup:
  await move_versions(session)

  async def keep() -> None:
    """The test's transaction outlives the run's."""

  monkeypatch.setattr(session, "commit", session.flush)
  monkeypatch.setattr(session, "rollback", keep)
  configured = {
    "GOOGLE_CLIENT_ID": "google-id",
    "GOOGLE_CLIENT_SECRET": "google-secret",
    "DROPBOX_APP_KEY": "dropbox-key",
    "DROPBOX_APP_SECRET": "dropbox-secret",
    "CREDENTIALS_ENCRYPTION_KEY": "the-deployments-secret",
    "FRONTEND_BASE_URL": APP,
  }
  for name, value in configured.items():
    monkeypatch.setattr(settings, name, value)
  fakes, log = Fakes(monkeypatch), LogSpy()

  def brand(host: str, **_: Any) -> Any:
    return dataclasses.make_dataclass("Brand", ["domain"])("byra.example.se") if host == "byra.example.se" else None

  fakes.patch(connect_routes.branding, "resolve_brand_by_host", brand)
  fakes.patch(sync, "perform_sync", DONE)
  for provider in (google_drive_provider, dropbox_provider):
    fakes.patch(provider, "revoke")
    fakes.patch(provider, "exchange_code", CloudGrant("refresh-token", "backup@example.com"))
  ctx = dataclasses.replace(create_extension_context(session, str(user.id), str(company), "cloud-backup"), log=log)
  backup = Backup(Records(session, company, user.id, monkeypatch), ctx, log, fakes)
  monkeypatch.setattr(routes, "enqueue_job", lambda *job: backup.jobs.append(job))
  return backup


@pytest.fixture
def no_dropbox(backup: Backup, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "DROPBOX_APP_KEY", "")
  monkeypatch.setattr(settings, "DROPBOX_APP_SECRET", "")


class TestConnect:
  @pytest.mark.parametrize(
    ("method", "path"), [("POST", "/connect"), ("GET", "/oauth/complete"), ("POST", "/disconnect"), ("PUT", "/schedule"), ("POST", "/sync")]
  )
  async def test_an_unknown_provider_is_refused_never_a_default(self, backup: Backup, method: str, path: str) -> None:
    answer = await backup.call(method, path, provider="onedrive")
    assert (answer.status_code, json_of(answer)) == (400, {"error": "unknown_provider"})

  @pytest.mark.parametrize("params", [{}, {"provider": "google_drive"}])
  async def test_google_drive_also_for_a_request_that_names_none(self, backup: Backup, params: dict[str, str]) -> None:
    answer = await backup.call("POST", "/connect", **params)
    assert answer.status_code == 200
    url = json_of(answer)["url"]
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    asked = query(url)
    verified = verify_oauth_state(asked.pop("state"))
    assert verified is not None
    assert (verified.user_id, verified.company_id, verified.origin) == (backup.ctx.user_id, backup.ctx.company_id, APP)
    assert asked == {
      "client_id": "google-id",
      "redirect_uri": f"{APP}{ROOT}/oauth/callback",
      "response_type": "code",
      "scope": "openid email https://www.googleapis.com/auth/drive.file",
      "access_type": "offline",
      "prompt": "consent",
      "include_granted_scopes": "true",
    }

  async def test_dropbox_with_offline_access_to_its_app_folder(self, backup: Backup) -> None:
    url = json_of(await backup.call("POST", "/connect", provider="dropbox"))["url"]
    assert url.startswith("https://www.dropbox.com/oauth2/authorize?")
    asked = query(url)
    assert verify_oauth_state(asked.pop("state")) is not None
    assert asked == {
      "client_id": "dropbox-key",
      "redirect_uri": f"{APP}{ROOT}/oauth/dropbox/callback",
      "response_type": "code",
      "token_access_type": "offline",
      "scope": "files.content.write files.content.read account_info.read",
      "force_reapprove": "true",
    }

  @pytest.mark.usefixtures("no_dropbox")
  async def test_refuses_a_provider_without_credentials_here(self, backup: Backup) -> None:
    answer = await backup.call("POST", "/connect", provider="dropbox")
    assert (answer.status_code, json_of(answer)) == (400, {"error": "provider_not_configured"})

  @pytest.mark.parametrize(("page", "origin"), [(BRAND, BRAND), ("https://evil.example.com", APP)])
  async def test_the_state_records_a_brands_page_and_the_app_for_any_other(self, backup: Backup, page: str, origin: str) -> None:
    asked = query(json_of(await backup.call("POST", "/connect", host="https://api.example.se", headers={"Origin": page}))["url"])
    assert asked["redirect_uri"] == f"{APP}{ROOT}/oauth/callback"
    verified = verify_oauth_state(asked["state"])
    assert verified is not None
    assert verified.origin == origin


class TestCallback:
  @pytest.mark.parametrize(("path", "provider"), [("/oauth/callback", "google_drive"), ("/oauth/dropbox/callback", "dropbox")])
  async def test_forwards_the_answer_without_auth_to_where_the_flow_started(self, backup: Backup, path: str, provider: str) -> None:
    assert route("GET", path).skip_auth
    state = backup.state(BRAND)
    answer = await backup.call("GET", path, code="provider-code", state=state)
    assert answer.status_code == 307
    target = answer.headers["location"]
    assert target.startswith(f"{BRAND}{ROOT}/oauth/complete?")
    assert query(target) == {"code": "provider-code", "state": state, "provider": provider}

  async def test_answers_the_web_page_the_redirect_as_json(self, backup: Backup) -> None:
    answer = await backup.call("GET", "/oauth/callback", error="access_denied", state=backup.state(BRAND), headers={"Accept": "application/json"})
    assert answer.status_code == 200
    assert answer.headers["cache-control"] == "no-store"
    assert query(json_of(answer)["redirect"])["error"] == "access_denied"

  async def test_forwards_a_state_that_does_not_verify_to_the_app(self, backup: Backup) -> None:
    answer = await backup.call("GET", "/oauth/callback", code="provider-code", state="forged")
    assert answer.headers["location"].startswith(f"{APP}{ROOT}/oauth/complete?")

  async def test_stores_the_connection_and_starts_the_first_backup(self, backup: Backup) -> None:
    landed = await backup.complete(provider="dropbox", code="provider-code", state=backup.state(BRAND))
    assert dropbox_provider.exchange_code.args == [(APP, "provider-code")]  # type: ignore[attr-defined]
    assert landed == f"{BRAND}/settings/backup?cloud_backup=connected_first&provider=dropbox"
    stored = await backup.records.stored("dropbox_connection")
    assert decrypt_token(stored["refresh_token_encrypted"]) == "refresh-token"
    assert stored["account_email"] == "backup@example.com"
    assert await backup.records.stored("dropbox_schedule") == {**SCHEDULE, "hour_local": 5}
    assert await backup.records.keys() == ["dropbox_connection", "dropbox_schedule"]
    assert backup.jobs == [("backup.first_sync", backup.ctx.user_id, backup.ctx.company_id, "dropbox", APP)]

  async def test_a_reconnect_keeps_the_schedule_and_lands_on_the_app(self, backup: Backup) -> None:
    await backup.records.store("google_drive_schedule", {**SCHEDULE, "enabled": False})
    landed = await backup.complete(code="provider-code", state=backup.state())
    assert landed == f"{APP}/settings/backup?cloud_backup=connected&provider=google_drive"
    assert (await backup.records.stored())["enabled"] is False

  async def test_stores_nothing_when_the_storage_box_was_unticked(self, backup: Backup) -> None:
    google_drive_provider.exchange_code.answer = CloudScopeMissingError("Google Drive", "granted: openid email")  # type: ignore[attr-defined]
    landed = await backup.complete(provider="google_drive", code="provider-code", state=backup.state())
    assert query(landed) == {"cloud_backup": "error", "provider": "google_drive", "reason": "missing_scope"}
    assert (await backup.records.keys(), backup.jobs) == ([], [])
    # The person's choice, not our failure.
    assert backup.log.of("error") == []

  async def test_says_why_an_exchange_failed(self, backup: Backup) -> None:
    google_drive_provider.exchange_code.answer = RuntimeError("x" * 100)  # type: ignore[attr-defined]
    landed = await backup.complete(code="provider-code", state=backup.state())
    assert query(landed)["reason"] == "x" * 80
    assert await backup.records.keys() == []

  @pytest.mark.parametrize(
    ("params", "reason"),
    [
      (lambda backup: {"error": "access_denied", "state": backup.state()}, "access_denied"),
      (lambda backup: {"state": backup.state()}, "missing_params"),
      (lambda _: {"code": "c"}, "missing_params"),
      (lambda _: {"code": "c", "state": "forged"}, "invalid_state"),
      (lambda backup: {"code": "c", "state": backup.state(user_id="someone-else")}, "state_mismatch"),
    ],
  )
  async def test_refuses_an_answer_that_is_not_this_persons(self, backup: Backup, params: Callable[[Backup], dict[str, str]], reason: str) -> None:
    assert query(await backup.complete(**params(backup)))["reason"] == reason
    assert google_drive_provider.exchange_code.calls == []  # type: ignore[attr-defined]


class TestStatus:
  async def test_reports_each_provider_and_google_drive_at_the_top(self, backup: Backup) -> None:
    await backup.records.store("google_drive_connection", connection(account_email="a@example.com"))
    await backup.records.store("google_drive_last_sync", DONE.last_sync)  # type: ignore[arg-type]
    await backup.records.store("google_drive_schedule", SCHEDULE)
    await backup.records.store("dropbox_connection", connection(account_email="b@example.com", status="needs_reauth"))
    healthy = {"connected": True, "needs_reauth": False, "account_email": "a@example.com", "connected_at": "2026-01-01T00:00:00.000Z"}
    healthy |= {"last_sync": DONE.last_sync, "schedule": SCHEDULE}
    dropbox = {"provider": "dropbox", "configured": True, "connected": True, "needs_reauth": True, "account_email": "b@example.com"}
    # Flagged before the reason was recorded: a dead token.
    dropbox |= {"reauth_reason": "token_revoked", "connected_at": "2026-01-01T00:00:00.000Z", "last_sync": None, "schedule": None}
    assert await backup.status() == {"providers": [{"provider": "google_drive", "configured": True, "reauth_reason": None, **healthy}, dropbox], **healthy}

  async def test_says_why_a_connection_needs_reconnecting(self, backup: Backup) -> None:
    await backup.records.store("google_drive_connection", connection(status="needs_reauth", needs_reauth_reason="missing_scope"))
    google = (await backup.status())["providers"][0]
    assert (google["needs_reauth"], google["reauth_reason"]) == (True, "missing_scope")

  @pytest.mark.usefixtures("no_dropbox")
  async def test_flags_a_provider_this_deployment_cannot_use(self, backup: Backup) -> None:
    assert [own["configured"] for own in (await backup.status())["providers"]] == [True, False]

  async def test_a_dropbox_connection_is_not_a_google_one_at_the_top(self, backup: Backup) -> None:
    await backup.records.store("dropbox_connection", connection())
    status = await backup.status()
    assert (status["connected"], status["account_email"]) == (False, None)


class TestDisconnect:
  async def disconnect(self, backup: Backup, provider: str = "google_drive") -> list[tuple[Any, ...]]:
    """What was revoked at the provider."""
    answer = await backup.call("POST", "/disconnect", provider=provider)
    assert (answer.status_code, json_of(answer)) == (200, {"ok": True})
    assert f"{provider}_connection" not in await backup.records.keys()
    revoke: Any = {"google_drive": google_drive_provider, "dropbox": dropbox_provider}[provider].revoke
    return revoke.args

  async def test_clears_only_that_providers_records(self, backup: Backup) -> None:
    for provider in ("google_drive", "dropbox"):
      for key, value in (("connection", connection()), ("last_sync", {"at": "x", "folder_id": "f"}), ("schedule", SCHEDULE)):
        await backup.records.store(f"{provider}_{key}", value)
    await self.disconnect(backup, "dropbox")
    assert await backup.records.keys() == ["google_drive_connection", "google_drive_last_sync", "google_drive_schedule"]

  async def test_revokes_a_grant_no_other_company_uses(self, backup: Backup, user: User) -> None:
    await backup.records.store("google_drive_connection", connection())
    other = await make_company(backup.records.session, user, active=False)
    # The same account at the other provider, and another account at this one.
    await backup.records.store("dropbox_connection", connection(), company=other)
    await backup.records.store("google_drive_connection", connection(account_email="else@example.com"), company=other)
    assert await self.disconnect(backup) == [("rt", APP)]

  async def test_does_not_revoke_a_grant_another_company_uses(self, backup: Backup, user: User) -> None:
    await backup.records.store("google_drive_connection", connection())
    await backup.records.store("google_drive_connection", connection(), company=await make_company(backup.records.session, user, active=False))
    assert await self.disconnect(backup) == []

  async def test_does_not_revoke_without_an_account_to_compare(self, backup: Backup) -> None:
    await backup.records.store("google_drive_connection", connection(account_email=""))
    assert await self.disconnect(backup) == []

  async def test_does_not_revoke_when_it_cannot_tell(self, backup: Backup, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*_: Any) -> bool:
      raise RuntimeError("timeout")

    monkeypatch.setattr(routes, "_grant_shared_with_other_company", fail)
    await backup.records.store("google_drive_connection", connection())
    assert await self.disconnect(backup) == []

  @pytest.mark.usefixtures("no_dropbox")
  async def test_works_when_the_deployment_lost_its_credentials(self, backup: Backup) -> None:
    await backup.records.store("dropbox_connection", connection())
    dropbox_provider.revoke.answer = RuntimeError("not configured")  # type: ignore[attr-defined]
    await self.disconnect(backup, "dropbox")


class TestSchedule:
  async def save(self, backup: Backup, status: int = 200, provider: str = "google_drive", **body: Any) -> Any:
    answer = await backup.call("PUT", "/schedule", provider=provider, body=body)
    assert answer.status_code == status
    return json_of(answer).get("data")

  async def test_creates_the_named_providers_schedule(self, backup: Backup) -> None:
    saved = await self.save(backup, provider="dropbox", enabled=True, hour_local=4)
    assert await backup.records.keys() == ["dropbox_schedule"]
    assert await backup.records.stored("dropbox_schedule") == saved
    # The UTC hour follows today's offset.
    assert (saved["hour_local"], saved["hour_utc"] in (2, 3)) == (4, True)

  async def test_an_old_clients_utc_hour_clears_the_local_one(self, backup: Backup) -> None:
    await backup.records.store("google_drive_schedule", {**SCHEDULE, "hour_local": 5})
    await self.save(backup, enabled=True, hour_utc=14)
    stored = await backup.records.stored()
    assert stored == {**SCHEDULE, "hour_utc": 14}
    assert not is_schedule_due(stored, datetime(2026, 7, 12, 3, 30, tzinfo=UTC))
    assert is_schedule_due(stored, datetime(2026, 7, 12, 14, 1, tzinfo=UTC))

  async def test_notes_when_it_was_switched_on_not_when_it_moved(self, backup: Backup) -> None:
    await backup.records.store("google_drive_schedule", {**SCHEDULE, "enabled": False})
    switched_on = (await self.save(backup, enabled=True, hour_local=5))["enabled_at"]
    assert iso(datetime.now(UTC) - timedelta(minutes=1)) < switched_on <= iso(datetime.now(UTC))
    await backup.records.write_elsewhere(enabled_at="2026-07-01T08:00:00.000Z")
    assert (await self.save(backup, enabled=True, hour_local=7))["enabled_at"] == "2026-07-01T08:00:00.000Z"

  async def test_the_member_who_saves_becomes_its_owner(self, backup: Backup, other_user: User) -> None:
    await backup.records.store("google_drive_schedule", SCHEDULE, user_id=other_user.id)
    await self.save(backup, enabled=True, hour_local=7)
    assert await backup.records.owner() == UUID(backup.ctx.user_id)

  async def test_keeps_a_claim_a_run_took_in_between(self, backup: Backup) -> None:
    await backup.records.store("google_drive_schedule", SCHEDULE)
    claim = {"sync_started_at": "2026-07-12T12:00:00.000Z", "sync_started_by": "cron"}
    backup.records.after_read(lambda: backup.records.write_elsewhere(**claim))
    saved = await self.save(backup, enabled=True, hour_local=7)
    assert saved == await backup.records.stored()
    assert saved.items() >= {"hour_local": 7, **claim}.items()

  async def test_does_not_bring_back_a_claim_released_in_between(self, backup: Backup) -> None:
    await backup.records.store("google_drive_schedule", {**SCHEDULE, "sync_started_at": "2026-07-12T12:00:00.000Z", "sync_started_by": "cron"})
    outcome = {"sync_started_at": None, "sync_started_by": None, "last_auto_sync_status": "error", "consecutive_failures": 1}
    backup.records.after_read(lambda: backup.records.write_elsewhere(**outcome))
    saved = await self.save(backup, enabled=True, hour_local=7)
    assert saved == await backup.records.stored()
    assert saved.items() >= {"hour_local": 7, **outcome}.items()

  async def test_is_a_conflict_when_disconnected_meanwhile(self, backup: Backup) -> None:
    await backup.records.store("google_drive_schedule", SCHEDULE)
    backup.records.after_read(backup.records.remove)
    await self.save(backup, 409, enabled=True, hour_local=7)
    assert await backup.records.keys() == []

  @pytest.mark.parametrize("hour", [{}, {"hour_local": 24}, {"hour_local": 5.5}, {"hour_local": "5"}, {"hour_local": True}, {"hour_utc": -1}])
  async def test_needs_a_whole_hour_of_the_day(self, backup: Backup, hour: dict[str, Any]) -> None:
    answer = await backup.call("PUT", "/schedule", body={"enabled": True, **hour})
    assert (answer.status_code, json_of(answer)) == (400, {"error": "hour_local must be an integer between 0 and 23"})
    assert await backup.records.keys() == []

  async def test_needs_to_know_whether_it_is_on(self, backup: Backup) -> None:
    answer = await backup.call("PUT", "/schedule", body={"enabled": "yes", "hour_local": 5})
    assert (answer.status_code, json_of(answer)) == (400, {"error": "enabled must be a boolean"})


class TestSyncNow:
  async def test_is_refused_while_another_run_holds_the_destination(self, backup: Backup) -> None:
    await backup.records.store("dropbox_schedule", {**SCHEDULE, "sync_started_at": iso(datetime.now(UTC)), "sync_started_by": "cron"})
    answer = await backup.call("POST", "/sync", provider="dropbox", body={"include_documents": True})
    assert (answer.status_code, json_of(answer)) == (409, {"error": "sync_in_progress"})
    assert backup.fakes.perform_sync.calls == []

  async def test_runs_under_the_claim_and_answers_its_summary(self, backup: Backup) -> None:
    await backup.records.store("google_drive_schedule", SCHEDULE)

    async def syncing(**_: Any) -> SyncDone:
      assert (await backup.records.stored())["sync_started_by"] == "manual"
      return DONE

    backup.fakes.perform_sync.answer = syncing
    answer = await backup.call("POST", "/sync")
    assert answer.status_code == 200
    assert json_of(answer)["data"] == {**DONE.last_sync, "web_view_link": DONE.web_view_link, "uploaded_count": 1, "skipped_count": 2}
    [(_, given)] = backup.fakes.perform_sync.calls
    assert given == {
      "company_id": UUID(backup.ctx.company_id),
      "user_id": UUID(backup.ctx.user_id),
      "origin": APP,
      "provider": google_drive_provider,
      "include_documents": True,
      "allow_document_fallback": False,
    }
    assert (await backup.records.stored())["sync_started_at"] is None

  async def test_passes_on_what_was_asked_for(self, backup: Backup) -> None:
    await backup.call("POST", "/sync", provider="dropbox", body={"include_documents": False, "allow_document_fallback": True})
    [(_, given)] = backup.fakes.perform_sync.calls
    assert (given["provider"], given["include_documents"], given["allow_document_fallback"]) == (dropbox_provider, False, True)

  @pytest.mark.parametrize(
    ("result", "status", "body"),
    [
      (SyncFailed("not_connected", "m"), 400, {"error": "not_connected"}),
      (SyncFailed("needs_reauth", "m", reauth_reason="missing_scope"), 400, {"error": "needs_reauth", "reauth_reason": "missing_scope"}),
      (SyncFailed("archive_too_large", "m", 9, 5), 413, {"error": "archive_too_large", "size_bytes": 9, "size_limit_bytes": 5}),
      (SyncFailed("upload_failed", "Drive upload failed: 500"), 500, {"error": "Drive upload failed: 500"}),
      (RuntimeError("Drive quota exceeded"), 500, {"error": "Drive quota exceeded"}),
    ],
  )
  async def test_says_how_it_failed(self, backup: Backup, result: Any, status: int, body: dict[str, Any]) -> None:
    backup.fakes.perform_sync.answer = result
    answer = await backup.call("POST", "/sync")
    assert (answer.status_code, json_of(answer)) == (status, body)


class TestFirstSync:
  @pytest.fixture(autouse=True)
  def _on_the_tests_session(self, backup: Backup, monkeypatch: pytest.MonkeyPatch) -> None:
    class SessionContext:
      async def __aenter__(self) -> AsyncSession:
        return backup.records.session

      async def __aexit__(self, *_: Any) -> None:
        return None

    monkeypatch.setattr(jobs, "AsyncSessionMaker", SessionContext)
    monkeypatch.setattr(jobs, "log", backup.log)

  async def run(self, backup: Backup) -> None:
    await jobs.run_first_sync(backup.ctx.user_id, backup.ctx.company_id, "google_drive", APP)

  async def test_backs_up_with_documents_or_without_those_that_do_not_fit(self, backup: Backup) -> None:
    await backup.records.store("google_drive_schedule", SCHEDULE)
    await self.run(backup)
    [(_, given)] = backup.fakes.perform_sync.calls
    assert (given["company_id"], given["include_documents"], given["allow_document_fallback"]) == (UUID(backup.ctx.company_id), True, True)
    assert (await backup.records.stored())["sync_started_at"] is None
    assert backup.log.lines == []

  async def test_leaves_it_to_a_run_already_in_progress(self, backup: Backup) -> None:
    await backup.records.store("google_drive_schedule", {**SCHEDULE, "sync_started_at": iso(datetime.now(UTC)), "sync_started_by": "cron"})
    await self.run(backup)
    assert backup.fakes.perform_sync.calls == []
    assert [args[0] for args in backup.log.of("info")] == ["initial google_drive sync left to the run already in progress"]

  async def test_may_run_as_long_as_the_route_did_and_self_hosted_as_long_as_its_claim(self) -> None:
    assert broker.get_actor("backup.first_sync").options["time_limit"] == 800_000
    assert jobs.first_sync_time_limit_ms(self_hosted=False) == 800_000
    assert jobs.first_sync_time_limit_ms(self_hosted=True) == 6 * 60 * 60 * 1000

  async def test_logs_a_failure(self, backup: Backup) -> None:
    backup.fakes.perform_sync.answer = RuntimeError("Drive quota exceeded")
    await self.run(backup)
    assert [args[0] for args in backup.log.of("error")] == ["initial google_drive sync after connect failed"]
