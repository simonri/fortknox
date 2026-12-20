// Web copy of prepaidDeduction from Accounted's src/lib/documents/reading/assemble.ts (documents), TS body unchanged, for the Inkorg's focus decision (lib/inkorg/decision.ts, documents.api.06); the rest of the file is server-side (services/api/src/api/documents/reading/assemble.py).
import { roundOre } from "@/lib/money";

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

const recordOf = (value: unknown): Record<string, unknown> =>
  isRecord(value) ? value : {};

function num(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value)
    ? value
    : undefined;
}

/**
 * What the extraction's totals deduct from the total as settled before this
 * payment (BT-113: an applied balance, a credit, a deposit), signed like the
 * total so that the amount due is total minus it; 0 for none. Read as a
 * magnitude, whichever sign it was printed with; one larger than the total
 * is no reading of a deduction and counts as none (crm#1518).
 */
export function prepaidDeduction(totals: unknown): number {
  const { total, prepaidAmount } = recordOf(totals);
  const sum = num(total);
  const prepaid = num(prepaidAmount);
  if (sum === undefined || prepaid === undefined || prepaid === 0) return 0;
  const magnitude = roundOre(Math.abs(prepaid));
  if (magnitude > roundOre(Math.abs(sum))) return 0;
  return sum < 0 ? -magnitude : magnitude;
}
