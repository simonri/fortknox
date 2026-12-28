import { z } from "zod";

/**
 * Web copy of the bag helpers of Accounted's src/lib/bookkeeping/dimension-resolver.ts (bookkeeping.delta.22; the
 * server-side port is services/api/src/api/dimensions/resolver.py). Only what the browser runs;
 * the bag schemas, coerceDimensionsBag and dimensionsBagKey by parties.delta.03 for the registration lines.
 */

/** SIE dimension numbers with first-class mirror columns. */
export const DIM_COST_CENTER = "1";
export const DIM_PROJECT = "6";

const DimensionKeySchema = z
  .string()
  .regex(/^[1-9]\d*$/, "Dimensionsnyckel måste vara ett SIE-dimensionsnummer");
const DimensionCodeSchema = z
  .string()
  .min(1)
  .max(40)
  .regex(/^[^"{}]+$/, 'Dimensionskod får inte innehålla ", { eller }');
export const DimensionsBagSchema = z.record(
  DimensionKeySchema,
  DimensionCodeSchema,
);

export type LineDimensions = Record<string, string>;

export interface DimensionAliasInput {
  dimensions?: LineDimensions | null;
  cost_center?: string | null;
  project?: string | null;
}

/**
 * Merge the explicit `dimensions` bag with the deprecated cost_center/project
 * aliases into one canonical map. The explicit bag wins per key; aliases only
 * fill keys the bag does not set. Empty/blank values and non-numeric keys are
 * dropped so the stored map never carries junk entries.
 */
export function normalizeLineDimensions(
  line: DimensionAliasInput,
): LineDimensions {
  const out: LineDimensions = {};

  const costCenter = line.cost_center?.trim();
  if (costCenter) out[DIM_COST_CENTER] = costCenter;
  const project = line.project?.trim();
  if (project) out[DIM_PROJECT] = project;

  if (line.dimensions) {
    for (const [key, value] of Object.entries(line.dimensions)) {
      if (!/^\d+$/.test(key) || Number(key) < 1) continue;
      // Canonical numeric form: '01' and '1' must land on the same key.
      const dimNo = String(Number(key));
      const trimmed = typeof value === "string" ? value.trim() : "";
      if (!trimmed) {
        // Explicit empty string in the bag means "clear this dimension": it
        // must also override a non-empty alias, so remove any alias-filled key.
        delete out[dimNo];
        continue;
      }
      out[dimNo] = trimmed;
    }
  }

  return out;
}

/**
 * Merge a line/item-level dimensions bag over a document-level default. The
 * override wins per key; an explicit empty-string override clears the key.
 * Returns undefined when the merged bag is empty so callers can assign it to
 * an optional field without writing `{}` noise.
 */
export function mergeDimensionBags(
  base?: LineDimensions | null,
  override?: LineDimensions | null,
): LineDimensions | undefined {
  if (!base && !override) return undefined;
  const merged = normalizeLineDimensions({
    dimensions: { ...(base ?? {}), ...(override ?? {}) },
  });
  return Object.keys(merged).length > 0 ? merged : undefined;
}

/**
 * Boundary validator for an untyped dimensions bag (staged pending-operation
 * params, tool payloads). Delegates to DimensionsBagSchema (the exact schema
 * the API layer uses) so the staged path cannot drift from API validation.
 * Whole-bag semantics: a bag containing ANY invalid entry is rejected
 * (returns undefined) rather than partially salvaged; staged payloads were
 * already schema-validated at staging time, so an invalid entry here means
 * drift or tampering: booking then proceeds without dimensions, which are
 * never load-bearing for validity. Interior normalization
 * (normalizeLineDimensions) stays permissive on charset by design: it must
 * preserve legacy DB values verbatim on reversal/correction; this function is
 * the input gate.
 */
export function coerceDimensionsBag(raw: unknown): LineDimensions | undefined {
  if (raw === undefined || raw === null) return undefined;
  const parsed = DimensionsBagSchema.safeParse(raw);
  if (!parsed.success) return undefined;
  const dims = normalizeLineDimensions({ dimensions: parsed.data });
  return Object.keys(dims).length > 0 ? dims : undefined;
}

/**
 * Stable serialization of a dimensions bag for grouping keys, so generators
 * that aggregate amounts per account can keep items with different dimension
 * tags on separate journal lines (account + bag = the aggregation identity).
 * Key order is canonicalized; '' means "no dimensions". Callers must pass a
 * NORMALIZED bag (mergeDimensionBags/normalizeLineDimensions output): an
 * unnormalized bag ('01' vs '1', untrimmed values) would key differently
 * from its normalized twin.
 */
export function dimensionsBagKey(dimensions?: LineDimensions): string {
  if (!dimensions) return "";
  return JSON.stringify(
    Object.keys(dimensions)
      .sort()
      .map((key) => [key, dimensions[key]]),
  );
}
