"""Build the ExtensionContext an integration's handlers get (port of src/lib/extensions/context-factory.ts).

The context gives an integration its database session, event emission, settings, storage, logging and core services
without importing core modules. Where the TS wrapped a Supabase client, this wraps the request's session:

- settings: extension_data rows of the company and extension (`key` defaults to 'settings'); `set` upserts on the
  table's unique (company_id, extension_id, key), `clear` deletes. Both run in a savepoint so a failure (a NULL value
  against `value jsonb NOT NULL`) raises without aborting the caller's transaction.
- storage: Fortknox's file storage under the key `<bucket>/<path>`, the public URL in Supabase's getPublicUrl shape
  (api.companies.public_files, RULINGS 7).
- services: the banking module's ingestion and cash-account reads (stubs until banking lands).
"""

from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts import service as cash_accounts_service
from api.common import logger as logger_module
from api.common.file_storage import file_storage
from api.common.js_error import database_error_fields
from api.common.js_json import js_stringify, to_js_value
from api.companies import public_files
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


# storage-js 2.110.7 DEFAULT_FILE_OPTIONS.contentType, and Supabase Storage's message for an upload to an existing
# path without x-upsert (409 Duplicate).
_STORAGE_JS_DEFAULT_CONTENT_TYPE = "text/plain;charset=UTF-8"
_STORAGE_DUPLICATE_MESSAGE = "The resource already exists"


class ExtensionStorage:
  """Storage accessor over Fortknox's file storage."""

  async def download(self, bucket: str, path: str) -> dict[str, Any]:
    """`{data, error?}`: the object's bytes, or None with the error message."""
    try:
      data = await file_storage().get(f"{bucket}/{path}")
    except Exception as e:
      return {"data": None, "error": str(e)}
    if data is None:
      return {"data": None, "error": "Object not found"}
    return {"data": data}

  async def upload(self, bucket: str, path: str, data: bytes, options: dict[str, Any] | None = None) -> dict[str, Any]:
    """`{path}`, or `{path: '', error}` when the upload failed.

    As storage-js's `upload` without `upsert`: an existing object is refused (Supabase Storage's 409), never
    overwritten. Without options the content type is storage-js's default; with options whose contentType is unset,
    the SDK sent the header value undefined, which fetch stringified."""
    if options is None:
      content_type = _STORAGE_JS_DEFAULT_CONTENT_TYPE
    else:
      content_type = options.get("contentType", "undefined")
      content_type = "null" if content_type is None else str(content_type)
    try:
      if await file_storage().get(f"{bucket}/{path}") is not None:
        return {"path": "", "error": _STORAGE_DUPLICATE_MESSAGE}
      await public_files.upload(bucket, path, data, content_type)
    except Exception as e:
      return {"path": "", "error": str(e)}
    return {"path": path}

  def get_public_url(self, bucket: str, path: str) -> str:
    return public_files.public_url(bucket, path)


class ExtensionServices:
  """Core services exposed to extensions."""

  async def ingest_transactions(
    self, session: AsyncSession, company_id: str, user_id: str, raw: list[dict[str, Any]], options: dict[str, Any] | None = None
  ) -> dict[str, Any]:
    return await transactions_service.ingest_transactions(session, company_id, user_id, raw, options)

  async def get_cash_accounts(self, session: AsyncSession, company_id: str, opts: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """The company's cash accounts, sorted `is_primary DESC, ledger_account ASC` (replaces ad-hoc reads of
    bank_connections.accounts_data for routing decisions)."""
    return await cash_accounts_service.list_for_company(session, company_id, opts)

  async def get_primary_cash_account(self, session: AsyncSession, company_id: str, currency: str | None = None) -> dict[str, Any] | None:
    """Primary cash account, optionally by currency, falling back to the global primary (the skattekonto
    __PRIMARY_SEK__ sentinel and transfer pairing use it)."""
    return await cash_accounts_service.get_primary(session, company_id, currency)


def create_extension_context(
  session: AsyncSession,
  user_id: str,
  company_id: str,
  extension_id: str,
  request_id: str | None = None,
) -> ExtensionContext:
  """A fully populated ExtensionContext. `request_id` (when the dispatcher supplies one) flows through the bound
  logger and is exposed on the context, so handlers can pass it into error_response_from_code for the envelope and
  the X-Request-Id header."""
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
    session=session,
    emit=emit,
    settings=ExtensionSettings(session, user_id, company_id, extension_id),
    storage=ExtensionStorage(),
    log=log,
    services=ExtensionServices(),
  )
