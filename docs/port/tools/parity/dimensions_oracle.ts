/**
 * The typed dimension errors of src/lib/bookkeeping/dimension-errors.ts as plain records, for the ledger.api.08 parity
 * fixtures (record_ledger_dimensions.py): what a constructed error carries (name, code, message, its public field)
 * and what assertMandatoryDimensions throws (the same record, or null when it does not throw).
 */
import {
  DimensionValidationError,
  type DimensionValidationIssue,
  MandatoryDimensionMissingError,
  type MandatoryDimensionViolation,
} from "@/lib/bookkeeping/dimension-errors";
import {
  type AccountDimensionRule,
  assertMandatoryDimensions,
} from "@/lib/bookkeeping/dimension-rules";

export function dimensionValidationErrorOf(issues: DimensionValidationIssue[]) {
  const error = new DimensionValidationError(issues);
  return {
    name: error.name,
    code: error.code,
    message: error.message,
    issues: error.issues,
  };
}

export function mandatoryDimensionMissingErrorOf(
  violations: MandatoryDimensionViolation[],
) {
  const error = new MandatoryDimensionMissingError(violations);
  return {
    name: error.name,
    code: error.code,
    message: error.message,
    violations: error.violations,
  };
}

export function assertMandatoryDimensionsOutcome(
  lines: Parameters<typeof assertMandatoryDimensions>[0],
  rules: AccountDimensionRule[],
) {
  try {
    assertMandatoryDimensions(lines, rules);
    return null;
  } catch (error) {
    if (!(error instanceof MandatoryDimensionMissingError)) throw error;
    return {
      name: error.name,
      code: error.code,
      message: error.message,
      violations: error.violations,
    };
  }
}
