"""Port of src/lib/extensions/__tests__/context-factory.test.ts (13 cases).

The TS mocked the Supabase client; here the settings accessor reads and writes extension_data in the migrated
database. A database error is forced by an `execute` that raises, where the TS mocked `{ error }`. The logger is
replaced by one that records `[module]`-prefixed calls, as the TS replaced createLogger with console calls.
"""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from api.common import logger as logger_module
from api.common.file_storage import LocalFileStorage
from api.companies import public_files
from api.events.bus import EventBus
from api.events.types import JournalEntryCommitted, event
from api.integrations import context_factory
from api.integrations.context_factory import create_extension_context
from api.models.user import User
from api.tests.fixtures.pg import scalar
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class ConsoleLogger:
  def __init__(self, module: str, calls: list[tuple[str, tuple[Any, ...]]]) -> None:
    self.prefix = f"[{module}]"
    self.calls = calls

  def info(self, message: str, *args: Any) -> None:
    self.calls.append(("log", (self.prefix, message, *args)))

  def warn(self, message: str, *args: Any) -> None:
    self.calls.append(("warn", (self.prefix, message, *args)))

  def error(self, message: str, *args: Any) -> None:
    self.calls.append(("error", (self.prefix, message, *args)))


@pytest.fixture
def console(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, tuple[Any, ...]]]:
  calls: list[tuple[str, tuple[Any, ...]]] = []
  monkeypatch.setattr(logger_module, "create_logger", lambda module, base=None: ConsoleLogger(module, calls))
  return calls


def make(session: AsyncSession, user: User, company: UUID, extension_id: str = "test-ext") -> Any:
  return create_extension_context(session, str(user.id), str(company), extension_id)


def failing_execute(message: str) -> Any:
  async def execute(*_args: Any, **_kwargs: Any) -> Any:
    raise ProgrammingError("statement", {}, Exception(message))

  return execute


async def stored(session: AsyncSession, company: UUID, extension_id: str, key: str) -> Any:
  return await scalar(session, "SELECT value FROM extension_data WHERE company_id = :c AND extension_id = :e AND key = :k", c=company, e=extension_id, k=key)


async def test_returns_context_with_correct_user_id_and_extension_id(session: AsyncSession, user: User, company: UUID) -> None:
  ctx = make(session, user, company)
  assert ctx.user_id == str(user.id)
  assert ctx.extension_id == "test-ext"


async def test_provides_the_database_session(session: AsyncSession, user: User, company: UUID) -> None:
  ctx = make(session, user, company)
  assert ctx.session is session


async def test_emit_delegates_to_event_bus_emit(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, user: User, company: UUID) -> None:
  bus = EventBus()
  monkeypatch.setattr(context_factory, "event_bus", bus)
  ctx = make(session, user, company)

  received: list[Any] = []

  async def handler(payload: Any, _session: Any) -> None:
    received.append(payload.to_wire())

  bus.on("journal_entry.committed", handler)

  await ctx.emit(event(JournalEntryCommitted(entry={"id": "e1"}, user_id="user-1", company_id="company-1")))

  assert received == [{"entry": {"id": "e1"}, "userId": "user-1", "companyId": "company-1"}]


async def test_log_methods_prefix_with_extension_id(console: list[tuple[str, tuple[Any, ...]]], session: AsyncSession, user: User, company: UUID) -> None:
  ctx = make(session, user, company, "my-ext")

  ctx.log.info("hello", 42)
  ctx.log.warn("caution")
  ctx.log.error("oops")

  assert console == [("log", ("[ext:my-ext]", "hello", 42)), ("warn", ("[ext:my-ext]", "caution")), ("error", ("[ext:my-ext]", "oops"))]


async def test_settings_get_queries_extension_data_table(session: AsyncSession, user: User, company: UUID) -> None:
  ctx = make(session, user, company, "mcp-server")
  await ctx.settings.set("settings", {"autoOcr": True})

  result = await ctx.settings.get("settings")

  assert result == {"autoOcr": True}


async def test_settings_get_without_key_defaults_to_settings(session: AsyncSession, user: User, company: UUID) -> None:
  ctx = make(session, user, company)
  await ctx.settings.set("settings", {"foo": "bar"})

  assert await ctx.settings.get() == {"foo": "bar"}


async def test_settings_get_returns_none_when_no_data(session: AsyncSession, user: User, company: UUID) -> None:
  ctx = make(session, user, company)
  assert await ctx.settings.get("missing-key") is None


async def test_settings_set_upserts_into_extension_data_table(session: AsyncSession, user: User, company: UUID) -> None:
  ctx = make(session, user, company)
  await ctx.settings.set("my-key", {"value": 123})
  await ctx.settings.set("my-key", {"value": 456})

  assert await stored(session, company, "test-ext", "my-key") == {"value": 456}
  assert await scalar(session, "SELECT count(*) FROM extension_data WHERE company_id = :c", c=company) == 1


async def test_settings_set_serialises_the_value_as_json_stringify(session: AsyncSession, user: User, company: UUID) -> None:
  # supabase-js sent JSON.stringify(value): 1.0 is 1, NaN is null, a Date its ISO string, a numeric a number.
  ctx = make(session, user, company)
  await ctx.settings.set("float", {"n": 1.0})
  await ctx.settings.set("nan", {"x": float("nan"), "y": float("inf")})
  at = datetime(2026, 1, 2, 3, 4, 5, 678000, tzinfo=UTC)
  await ctx.settings.set("typed", {"at": at, "amount": Decimal("12.50"), "id": UUID("00000000-0000-0000-0000-000000000001")})

  text_of = "SELECT value::text FROM extension_data WHERE company_id = :c AND extension_id = 'test-ext' AND key = :k"
  assert await scalar(session, text_of, c=company, k="float") == '{"n": 1}'
  assert await stored(session, company, "test-ext", "nan") == {"x": None, "y": None}
  assert await stored(session, company, "test-ext", "typed") == {
    "at": "2026-01-02T03:04:05.678Z",
    "amount": 12.5,
    "id": "00000000-0000-0000-0000-000000000001",
  }


async def test_settings_set_throws_when_the_database_returns_an_error(session: AsyncSession, user: User, company: UUID) -> None:
  ctx = make(session, user, company)

  # The `value jsonb NOT NULL` constraint refuses a null, as the TS mock's error said.
  with pytest.raises(RuntimeError, match=r"extension_data set failed for test-ext/my-key: .*not-null constraint"):
    await ctx.settings.set("my-key", None)
  # The savepoint kept the caller's transaction usable.
  assert await ctx.settings.get("my-key") is None


async def test_settings_clear_deletes_from_extension_data_table(session: AsyncSession, user: User, company: UUID) -> None:
  ctx = make(session, user, company)
  await ctx.settings.set("my-key", {"value": 1})

  await ctx.settings.clear("my-key")
  await ctx.settings.clear("my-key")  # no-op when the key does not exist

  assert await stored(session, company, "test-ext", "my-key") is None


async def test_settings_clear_throws_when_the_database_returns_an_error(
  monkeypatch: pytest.MonkeyPatch, session: AsyncSession, user: User, company: UUID
) -> None:
  ctx = make(session, user, company)
  monkeypatch.setattr(session, "execute", failing_execute("permission denied"))

  with pytest.raises(RuntimeError, match="extension_data clear failed"):
    await ctx.settings.clear("my-key")


async def test_storage_get_public_url_returns_url_string(session: AsyncSession, user: User, company: UUID) -> None:
  ctx = make(session, user, company)
  url = ctx.storage.get_public_url("documents", "path/to/file.pdf")
  assert isinstance(url, str)
  assert url.endswith("/storage/v1/object/public/documents/path/to/file.pdf")


class RecordingStorage(LocalFileStorage):
  """Local file storage that records the content type of each put."""

  def __init__(self, root: Path) -> None:
    super().__init__(root)
    self.content_types: dict[str, str] = {}

  async def put(self, key: str, content: bytes, content_type: str) -> None:
    self.content_types[key] = content_type
    await super().put(key, content, content_type)


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> RecordingStorage:
  recording = RecordingStorage(tmp_path)
  monkeypatch.setattr(context_factory, "file_storage", lambda: recording)
  monkeypatch.setattr(public_files, "file_storage", lambda: recording)
  return recording


async def test_storage_upload_refuses_an_existing_path_and_keeps_the_object(
  storage: RecordingStorage, session: AsyncSession, user: User, company: UUID
) -> None:
  # storage-js upload without `upsert`: Supabase Storage answers 409 for an existing path, returned as {path: '', error}.
  ctx = make(session, user, company)

  first = await ctx.storage.upload("documents", "a/file.txt", b"one")
  second = await ctx.storage.upload("documents", "a/file.txt", b"two", {"contentType": "image/png"})

  assert first == {"path": "a/file.txt"}
  assert second == {"path": "", "error": "The resource already exists"}
  assert await storage.get("documents/a/file.txt") == b"one"


async def test_storage_upload_content_type_defaults_as_storage_js(storage: RecordingStorage, session: AsyncSession, user: User, company: UUID) -> None:
  ctx = make(session, user, company)

  await ctx.storage.upload("documents", "plain.txt", b"x")
  await ctx.storage.upload("documents", "logo.png", b"x", {"contentType": "image/png"})

  assert storage.content_types == {"documents/plain.txt": "text/plain;charset=UTF-8", "documents/logo.png": "image/png"}
  assert (await ctx.storage.download("documents", "logo.png")) == {"data": b"x"}


async def test_services_ingest_transactions_is_a_function(session: AsyncSession, user: User, company: UUID) -> None:
  ctx = make(session, user, company)
  assert callable(ctx.services.ingest_transactions)
