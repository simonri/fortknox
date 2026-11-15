/**
 * Oracle for the lib/errors port (platform.api.04): the full structured-error registry in its spread order, and
 * the pure message mappers over JSON-able inputs. Recorded by record_platform_errors.py (which also generates
 * services/api/src/api/common/error_registry.py from registryDump); nothing here is Accounted code beyond the calls
 * it makes.
 */

import { foreignKeyRefusal } from "@/lib/errors/foreign-key-refusal";
import {
  classifyBankConnectionDenial,
  getBankConnectionErrorMessage,
  getErrorMessage,
  isSwedishUserMessage,
  looksLikeUserFacingSwedish,
} from "@/lib/errors/get-error-message";
import { getStructuredError } from "@/lib/errors/get-structured-error";
import {
  conflictCode,
  getErrorEntry,
  listErrorCodes,
} from "@/lib/errors/structured-errors";

/**
 * Every registered code with its entry, in listErrorCodes() order. `conflict` marks a DB_CONFLICTS name; `entry` is
 * JSON.stringify of the entry, so the key order of remediations (which reaches response bodies) survives the
 * recorder's key sorting.
 */
export function registryDump(): {
  code: string;
  conflict: boolean;
  entry: string;
}[] {
  return listErrorCodes().map((code) => ({
    code,
    conflict: code !== "CONFLICT" && conflictCode(code) === code,
    entry: JSON.stringify(getErrorEntry(code)),
  }));
}

/** The Swedish-text heuristics on one string. */
export function swedishChecks(text: string): { user: boolean; looks: boolean } {
  return {
    user: isSwedishUserMessage(text),
    looks: looksLikeUserFacingSwedish(text),
  };
}

/** getErrorMessage on a JSON value (a thrown Error is described as {"$error": message, ...own props}). */
export function errorMessage(
  value: unknown,
  options: Record<string, unknown> = {},
): string {
  return getErrorMessage(revive(value), options);
}

export function structuredError(value: unknown): unknown {
  return getStructuredError(revive(value));
}

export function fkRefusal(value: unknown): unknown {
  return foreignKeyRefusal(revive(value));
}

export function bankConnection(
  code: string,
  description: string | null,
): { message: string; denial: string | null } {
  return {
    message: getBankConnectionErrorMessage(code, description),
    denial: classifyBankConnectionDenial(code, description),
  };
}

function revive(value: unknown): unknown {
  if (
    value &&
    typeof value === "object" &&
    !Array.isArray(value) &&
    "$error" in value
  ) {
    const { $error, ...props } = value as Record<string, unknown>;
    return Object.assign(new Error(String($error)), props);
  }
  return value;
}
