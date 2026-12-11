import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of src/lib/bank-sync/sync-hold-message.ts:syncHoldMessage (banking.api.13; docs/port/manifest/stubs/platform.csv).
 * getErrorMessage asks it about every structured error, so it does not throw: it answers null ("no sentence of its
 * own"), which keeps the registry's sentence for a held-back sync until banking ports the real one.
 */
export function syncHoldMessage(
  _code: unknown,
  _details: unknown,
  _locale: "sv" | "en",
  _now: number = Date.now(),
): string | null {
  markPortStub("src/lib/bank-sync/sync-hold-message.ts:syncHoldMessage");
  return null;
}
