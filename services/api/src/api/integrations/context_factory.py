"""Build the ExtensionContext an integration's handlers get (port of src/lib/extensions/context-factory.ts).

The context gives an integration its database session, event emission, settings, logging and core services
without importing core modules. Where the TS wrapped a Supabase client, this wraps the request's session:

- settings: extension_data rows of the company and extension (`key` defaults to 'settings'); `set` upserts on the
  table's unique (company_id, extension_id, key), `clear` deletes. Both run in a savepoint so a failure (a NULL value
  against `value jsonb NOT NULL`) raises without aborting the caller's transaction.
- services: the banking module's transaction ingestion.
"""

from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common import logger as logger_module
from api.common.js_error import database_error_fields
from api.common.js_json import js_stringify, to_js_value
from api.events.bus import event_bus
from api.events.types import CoreEvent
from api.integrations.types import ExtensionContext, ExtensionLogger
from api.transactions import service as transactions_service


def _jsonb(value: Any) -> str | None:
  """The bind for a jsonb column: JSON text, or SQL NULL for null (what PostgREST stored for a JSON null)."""
  # JSON.stringify, as supabase-js serialised the body: 1.0 is 1, NaN is null, a Date its ISO string.
  return None if value is None else js_stringify(to_js_value(value))


def _db_message(error: Exception) -> str:
  fields = database_error_fields(error)
  message = fields.get("message") if fields else None
  return message if isinstance(message, str) else str(error)


class _ExtLogger:
  """A prefixed logger for an extension. When `bind` is supplied its fields (requestId, userId, companyId, ...) are
  merged into every log line."""

  def __init__(self, extension_id: str, bind: dict[str, Any] | None = None) -> None:
    module = f"ext:{extension_id}"
    self._logger = logger_module.create_logger(module, bind) if bind else logger_module.create_logger(module)

  def info(self, message: str, *args: Any) -> None:
    self._logger.info(message, *args)

  def warn(self, message: str, *args: Any) -> None:
    self._logger.warn(message, *args)

  def error(self, message: str, *args: Any) -> None:
    self._logger.error(message, *args)


@dataclass(frozen=True, slots=True)
class ExtensionSettings:
  """Settings accessor for extension-scoped key-value data."""

  session: AsyncSession
  user_id: str
  company_id: str
  extension_id: str

  async def get(self, key: str | None = None) -> Any:
    lookup_key = key if key is not None else "settings"
    try:
      async with self.session.begin_nested():
        value = (
          await self.session.execute(
            text("SELECT value FROM extension_data WHERE company_id = CAST(:c AS uuid) AND extension_id = :e AND key = :k"),
            {"c": self.company_id, "e": self.extension_id, "k": lookup_key},
          )
        ).scalar_one_or_none()
    except SQLAlchemyError:
      # .single() returned the error beside a null row, and the TS read only the row.
      return None
    return value

  async def set(self, key: str, value: Any) -> None:
    try:
      async with self.session.begin_nested():
        await self.session.execute(
          text(
            """INSERT INTO extension_data (user_id, company_id, extension_id, key, value)
            VALUES (CAST(:u AS uuid), CAST(:c AS uuid), :e, :k, CAST(:v AS jsonb))
            ON CONFLICT (company_id, extension_id, key)
            DO UPDATE SET user_id = EXCLUDED.user_id, value = EXCLUDED.value"""
          ),
          {"u": self.user_id, "c": self.company_id, "e": self.extension_id, "k": key, "v": _jsonb(value)},
        )
    except SQLAlchemyError as e:
      raise RuntimeError(f"extension_data set failed for {self.extension_id}/{key}: {_db_message(e)}") from e

  async def clear(self, key: str) -> None:
    """Remove a stored key. Use this to clear state instead of `set(key, None)`, which fails against the
    `value jsonb NOT NULL` constraint. No-op when the key does not exist."""
    try:
      async with self.session.begin_nested():
        await self.session.execute(
          text("DELETE FROM extension_data WHERE company_id = CAST(:c AS uuid) AND extension_id = :e AND key = :k"),
          {"c": self.company_id, "e": self.extension_id, "k": key},
        )
    except SQLAlchemyError as e:
      raise RuntimeError(f"extension_data clear failed for {self.extension_id}/{key}: {_db_message(e)}") from e


class ExtensionServices:
  """Core services exposed to extensions."""

  async def ingest_transactions(
    self, session: AsyncSession, company_id: str, user_id: str, raw: list[dict[str, Any]], options: dict[str, Any] | None = None
  ) -> dict[str, Any]:
    return await transactions_service.ingest_transactions(session, company_id, user_id, raw, options)


def create_extension_context(
  session: AsyncSession,
  user_id: str,
  company_id: str,
  extension_id: str,
  request_id: str | None = None,
  is_anonymous: bool | None = None,
) -> ExtensionContext:
  """A fully populated ExtensionContext. `request_id` (when the dispatcher supplies one) flows through the bound
  logger and is exposed on the context, so handlers can pass it into error_response_from_code for the envelope and
  the X-Request-Id header. `is_anonymous` is the dispatcher's answer from the authenticated user."""
  log_bindings: dict[str, Any] = {"userId": user_id, "companyId": company_id, "extensionId": extension_id}
  if request_id:
    log_bindings["requestId"] = request_id

  async def emit(event: CoreEvent) -> None:
    await event_bus.emit(event, session=session)

  log: ExtensionLogger = _ExtLogger(extension_id, log_bindings)
  return ExtensionContext(
    user_id=user_id,
    company_id=company_id,
    extension_id=extension_id,
    request_id=request_id,
    is_anonymous=is_anonymous,
    session=session,
    emit=emit,
    settings=ExtensionSettings(session, user_id, company_id, extension_id),
    log=log,
    services=ExtensionServices(),
  )
