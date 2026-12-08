/**
 * Stub of Accounted's src/extensions/general/arcim-migration/lib/sie-fetcher.ts (import_export.api.05): SieFetchFailure,
 * the shape of a failed year that the wizard (ArcimMigrationWorkspace) imports type-only, copied from the TS with
 * ProviderCallErrorCode and ProviderRefusalReason (src/lib/providers/with-provider-call.ts) spelled out. The
 * import_export module ports the file and replaces this one.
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
