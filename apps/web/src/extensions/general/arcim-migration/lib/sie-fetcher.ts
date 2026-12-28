/**
 * SieFetchFailure of Accounted's src/extensions/general/arcim-migration/lib/sie-fetcher.ts: the shape of a failed year,
 * as api.migration_providers.sie_fetcher answers it.
 */

type ProviderCallErrorCode =
  | "PROVIDER_AUTH_EXPIRED"
  | "PROVIDER_RESOURCE_FORBIDDEN"
  | "PROVIDER_LICENSE_MISSING"
  | "PROVIDER_API_MODULE_INACTIVE"
  | "BOKIO_PLAN_NO_API"
  | "PROVIDER_RATE_LIMITED"
  | "PROVIDER_UNREACHABLE"
  | "PROVIDER_TIMEOUT"
  | "PROVIDER_UPSTREAM_ERROR"
  | "PROVIDER_CONFIGURATION_ERROR";

export interface SieFetchFailure {
  code: ProviderCallErrorCode | "PROVIDER_SIE_FETCH_FAILED";
  reason?: "license" | "permission";
}
