"use client";

// Stub of Accounted's src/components/bookkeeping/year-end/K3TransitionCard.tsx (bookkeeping.web.10), brought in by
// bookkeeping.delta.08 for PreflightStep, which mounts it on every preflight. Unlike the throwing stubs, it renders
// nothing: at f55bc8614 the card renders nothing for every year that is not a company's first K3 year, and throwing
// would take the wizard's first step down for everyone. Its /bookkeeping/k3-transition routes (bookkeeping.api.13),
// the transition logic (closing.api.15) and ManualDifferencesEditor/TransitionSplitDialog (bookkeeping.web.11) are not
// ported. Row: docs/port/manifest/stubs/bookkeeping.csv.

import { markPortStub } from "@/lib/port-stub";

/**
 * The transition to K3 in the first K3 year (BFNAR 2012:1 kap. 35): the
 * component split of the fixed assets (35.18), the opening deferred tax or
 * the 35.27 relief, other adjustments against equity (35.11), and the facts
 * the transition notes state (35.31, 35.33). Posting is confirmed up front.
 */
export function K3TransitionCard(_props: { periodId: string }): null {
  markPortStub(
    "src/components/bookkeeping/year-end/K3TransitionCard.tsx:K3TransitionCard",
  );
  return null;
}
