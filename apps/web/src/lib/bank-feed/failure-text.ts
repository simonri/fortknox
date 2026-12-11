import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of src/lib/bank-feed/failure-text.ts:bankRefusalMessage (banking.api.11; docs/port/manifest/stubs/platform.csv).
 * getErrorMessage asks it about every structured error, so it does not throw: it answers null ("no sentence for this
 * provider code"), which keeps the envelope's own sentence for a bank's refusal until banking ports the real one.
 */
export function bankRefusalMessage(
  _code: unknown,
  _details: unknown,
  _locale: "sv" | "en",
): string | null {
  markPortStub("src/lib/bank-feed/failure-text.ts:bankRefusalMessage");
  return null;
}
