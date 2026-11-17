/**
 * Oracle for bookkeeping.api.10: cutoffPreviewFingerprint of lib/core/bookkeeping/kontantmetod-cutoff.ts over a
 * collection, with the lines built from it by buildCutoffLines the way the staging caller builds them. buildCutoffNote
 * is recorded straight from its module. Recorded by docs/port/tools/parity/record_bookkeeping_api10.py.
 */

import {
  buildCutoffLines,
  type CutoffCollection,
  cutoffPreviewFingerprint,
} from "@/lib/core/bookkeeping/kontantmetod-cutoff";
import type { EntityType } from "@/types";

export function fingerprint(
  collection: CutoffCollection,
  entityType: EntityType,
  periodEnd: string,
): string {
  return cutoffPreviewFingerprint({
    collection,
    lines: buildCutoffLines(
      collection.receivables,
      collection.payables,
      entityType,
    ),
    entityType,
    periodEnd,
  });
}
