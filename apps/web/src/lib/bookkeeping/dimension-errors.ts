/**
 * Stub for src/lib/bookkeeping/dimension-errors.ts (ledger, ledger.api.08). The web copy of getErrorMessage
 * (lib/errors/get-error-message.ts) reads it for DIMENSION_VALUE_INVALID, as services/api's
 * api.dimensions.service.format_dimension_validation_issues stub does; ledger replaces the body with the real port.
 */
import { PortStub } from "@/lib/port-stub";

export function formatDimensionValidationIssues(_raw: unknown): string | null {
  throw new PortStub(
    "src/lib/bookkeeping/dimension-errors.ts:formatDimensionValidationIssues",
  );
}
