/**
 * Oracle for bookkeeping.delta.27: the pure money half of lib/core/bookkeeping/kontantmetod-cutoff.ts at f55bc8614. A
 * refusal (the module's own errors carry a Swedish message the user reads) comes back as {refused}. Recorded by
 * docs/port/tools/parity/record_bookkeeping_delta27.py.
 */

import {
  buildCutoffLines,
  buildKontantmetodCarryPlan,
  buildKontantmetodManualCarryPlan,
  buildPaidBeforePostingCorrectionLines,
  type CutoffCollection,
  carryBusinessEventFacts,
  cutoffPreviewFingerprint,
  type KontantmetodCarryDoc,
  type RotPartialManualInvoice,
} from "@/lib/core/bookkeeping/kontantmetod-cutoff";
import type { EntityType } from "@/types";

function orRefusal<T>(
  build: () => T,
): T | { refused: string; code: string | null } {
  try {
    return build();
  } catch (err) {
    const code = (err as { code?: unknown }).code;
    return {
      refused: (err as Error).message,
      code: typeof code === "string" ? code : null,
    };
  }
}

export function carry(
  doc: KontantmetodCarryDoc & { chart?: unknown },
  entityType: EntityType,
) {
  const chart = doc.chart
    ? new Map(Object.entries(doc.chart as object))
    : undefined;
  return orRefusal(() => {
    const plan = buildKontantmetodCarryPlan(
      { ...doc, chart } as KontantmetodCarryDoc,
      entityType,
    );
    return { plan, facts: carryBusinessEventFacts(plan) };
  });
}

export function correction(
  args: Parameters<typeof buildPaidBeforePostingCorrectionLines>[0],
) {
  return orRefusal(() => ({
    lines: buildPaidBeforePostingCorrectionLines(args),
  }));
}

export function manual(target: RotPartialManualInvoice, lines: unknown) {
  return orRefusal(() => {
    const plan = buildKontantmetodManualCarryPlan(target, lines);
    return { plan, facts: carryBusinessEventFacts(plan) };
  });
}

type FingerprintArgs = Omit<
  Parameters<typeof cutoffPreviewFingerprint>[0],
  "lines"
>;

export function fingerprint(args: FingerprintArgs): string {
  const collection: CutoffCollection = args.collection;
  return cutoffPreviewFingerprint({
    ...args,
    lines: buildCutoffLines(
      collection.receivables,
      collection.payables,
      args.entityType,
    ),
  });
}
