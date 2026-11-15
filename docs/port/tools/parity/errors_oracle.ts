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
import {
  errorResponse,
  getStructuredError,
} from "@/lib/errors/get-structured-error";
import { zodErrorFieldIssues } from "@/lib/errors/refusal";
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

// ── prototype-key lookups (PLAN §1 decision 1: the quirks are ported or recorded) ─────────────────────────────

/** Object.prototype's own property names: the keys a plain-object record lookup answers without an own entry. */
export function prototypeKeys(): string[] {
  return Object.getOwnPropertyNames(Object.prototype);
}

/** A raw result as typeof plus String(): a function or an object survives the recorder's JSON encoding. */
function raw(value: unknown): { type: string; str: string } {
  return { type: typeof value, str: String(value) };
}

/** `record[key]` on a plain object without that own key, coerced the way the mappers interpolate it. */
export function recordGet(key: string): { type: string; str: string } {
  return raw(({} as Record<string, unknown>)[key]);
}

export function bankConnectionRaw(
  code: string,
  description: string | null,
): { type: string; str: string } {
  return raw(getBankConnectionErrorMessage(code, description));
}

export function errorMessageRaw(
  value: unknown,
  options: Record<string, unknown> = {},
): { type: string; str: string } {
  return raw(getErrorMessage(revive(value), options));
}

/** getStructuredError, every non-string field as typeof plus String(). */
export function structuredErrorRaw(value: unknown): Record<string, unknown> {
  const result = getStructuredError(revive(value)) as unknown as Record<
    string,
    unknown
  >;
  return Object.fromEntries(
    Object.entries(result).map(([k, v]) => [
      k,
      typeof v === "string" ? v : raw(v),
    ]),
  );
}

/** zodErrorFieldIssues for one invalid_type issue naming `expected` (SWEDISH_TYPE[expected] in swedishReason). */
export function invalidTypeFieldIssues(expected: string): unknown {
  // zodErrorFieldIssues reads only `issues`; this directory has no zod of its own to build a ZodError with.
  const error = {
    issues: [
      {
        code: "invalid_type",
        expected,
        path: ["amount"],
        message: `Invalid input: expected ${expected}, received number`,
      },
    ],
  };
  return zodErrorFieldIssues(
    error as unknown as Parameters<typeof zodErrorFieldIssues>[0],
  );
}

/** foreignKeyRefusal, every field as typeof plus String(). */
export function fkRefusalRaw(value: unknown): Record<string, unknown> | null {
  const result = foreignKeyRefusal(revive(value)) as unknown as Record<
    string,
    unknown
  > | null;
  if (result === null) return null;
  return Object.fromEntries(
    Object.entries(result).map(([k, v]) => [k, raw(v)]),
  );
}

/** errorResponse's status and JSON body, with a logger that drops every line. */
export async function errorResponseRaw(
  value: unknown,
): Promise<{ status: number; body: unknown }> {
  const silent = { error: () => {}, warn: () => {} };
  const res = errorResponse(revive(value), silent);
  return { status: res.status, body: await res.json() };
}
