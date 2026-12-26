"""The underlag sweep of a source connection (port of src/extensions/general/arcim-migration/lib/import-documents.ts,
started early by import_export.api.02 with the two refusals the route tells apart; the sweep is import_export.api.03's)."""

from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.migration_providers.provider_errors import FortnoxApiError, fortnox_api_error_code, fortnox_error_message, provider_refusal_reason
from api.settings import settings


def fortnox_document_scopes_approved() -> bool:
  """FORTNOX_DOCUMENT_SCOPES_APPROVED (src/lib/providers/fortnox/oauth.ts): whether the registered Fortnox app has
  Arkivplats and Koppla filer enabled. Unset means yes; anything but "true" means no."""
  value = settings.FORTNOX_DOCUMENT_SCOPES_APPROVED.strip()
  return value in ("", "true")


class FortnoxDocumentScopesRequiredError(Exception):
  """Fortnox refused the files: a missing scope, licence or user right. `refusal` is what it answered, for the log line of
  whoever catches it."""

  code = "PROVIDER_DOCUMENT_SCOPES_REQUIRED"

  def __init__(self, cause: object = None) -> None:
    super().__init__("Fortnox consent lacks archive/connectfile scope: reconnect required")
    self.refusal: dict[str, Any] = {}
    if isinstance(cause, FortnoxApiError):
      self.refusal = {
        "providerStatus": cause.status_code,
        "providerCode": fortnox_api_error_code(cause),
        "providerMessage": fortnox_error_message(cause),
        "reason": provider_refusal_reason(cause),
      }


class ProviderConnectionRefusedError(Exception):
  """The provider refused the connection, not one file: a token a fresh refresh could not revive (PROVIDER_AUTH_EXPIRED)
  or one that lacks the right (PROVIDER_RESOURCE_FORBIDDEN)."""

  def __init__(self, provider: str, code: Literal["PROVIDER_AUTH_EXPIRED", "PROVIDER_RESOURCE_FORBIDDEN"], provider_status: int) -> None:
    super().__init__(f"{provider} refused the connection ({provider_status}): reconnect required")
    self.provider = provider
    self.code = code
    self.provider_status = provider_status


async def import_provider_documents(
  session: AsyncSession, *, company_id: str, user_id: str, consent_id: str, dry_run: bool, cursor: str | None, saved_run: dict[str, Any] | None
) -> dict[str, Any]:
  """One time-budgeted slice of the sweep: the ImportDocumentsResult under its TS keys. A continuation starts no earlier
  than the point `saved_run` reached (document_import_run.continuation_cursor)."""
  raise PortStub("src/extensions/general/arcim-migration/lib/import-documents.ts:importProviderDocuments")
