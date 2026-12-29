"""What a provider's refusal is worth as evidence (ports of src/lib/providers/fortnox/completion-failure.ts and
src/lib/providers/read-refusal.ts, ported early by import_export.api.03)."""

from typing import Literal

from api.common.execution_budget import ExecutionBudgetExceeded, with_execution_deadline
from api.migration_providers import provider_client
from api.migration_providers.provider_client import ResolvedConsent
from api.migration_providers.provider_errors import ConsentResolutionError, ProviderCallError, fortnox_refusal

type CompletionBlockReason = Literal["PROVIDER_AUTH_EXPIRED", "PROVIDER_LICENSE_MISSING", "PROVIDER_RESOURCE_FORBIDDEN"]


def fortnox_completion_block(error: object) -> CompletionBlockReason | None:
  """The reason to suspend scheduled work on a Fortnox connection. Only explicit evidence may: an opaque 401/403 is
  insufficient, so a refusal blocks only when Fortnox named it with a code it documents."""
  if isinstance(error, ProviderCallError) and error.provider == "fortnox":
    if error.code == "PROVIDER_AUTH_EXPIRED" and error.provider_code in ("invalid_grant", "refresh_token_missing"):
      return error.code
    if error.code == "PROVIDER_LICENSE_MISSING" and error.provider_code in ("error_missing_license", "error_missing_app_license"):
      return error.code
  refusal = fortnox_refusal(error)
  if refusal and refusal.documented:
    return "PROVIDER_LICENSE_MISSING" if refusal.reason == "api_license" else "PROVIDER_RESOURCE_FORBIDDEN"
  return None


async def read_provider_refusal(error: Exception, provider: str, connection: ResolvedConsent, deadline: float) -> Exception:
  """readProviderRefusal: a 403 read against the token that drew it, with one company-information call. A 403 alone cannot
  tell a dead grant from a resource the token may not read; a token that still answers is alive, so the error comes back
  as PROVIDER_RESOURCE_FORBIDDEN (crm#1081). Anything else returns it unchanged. Out of time raises
  ExecutionBudgetExceeded. The caller decides which 403 needs the reading."""
  status = getattr(error, "status_code", None)
  if isinstance(error, ConsentResolutionError) or (status if status is not None else getattr(error, "status", None)) != 403:
    return error
  try:
    company = await with_execution_deadline(
      deadline,
      "provider-grant-probe",
      lambda: provider_client.fetch_company_info_direct(provider, connection["accessToken"], connection.get("providerCompanyId")),
    )
  except ExecutionBudgetExceeded:
    raise
  except Exception:
    return error
  if not company:
    return error
  return ProviderCallError("PROVIDER_RESOURCE_FORBIDDEN", provider, "Provider refused a resource on a grant that still answers", status=403)
