"use client";

import type { BulkSelection } from "@/lib/hooks/use-bulk-selection";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of RemoveSeveralBar from Accounted's src/components/inkorg/RemoveSeveralBar.tsx (documents.web.02, part 2),
 * with its props, for InkorgPage (part 1): the bar renders nothing and marks itself. The part that ports the bar
 * replaces this file.
 */
export function RemoveSeveralBar(_props: {
  selection: BulkSelection;
  selectableCount: number;
  putBackIds: ReadonlySet<string>;
  onRemoved: () => Promise<void>;
}) {
  markPortStub("src/components/inkorg/RemoveSeveralBar.tsx:RemoveSeveralBar");
  return null;
}
