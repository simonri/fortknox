"use client";

// Stub of Accounted's src/components/bookkeeping/year-end/DeferredTaxCard.tsx (bookkeeping.web.10), brought in by
// bookkeeping.delta.07 for DispositionsStep, which mounts it only while the dispositions response carries deferredTax
// (K3 years). The Fortknox closing service does not emit it yet, and the card's /bookkeeping/fiscal-periods/{id}/deferred-tax
// route and ManualDifferencesEditor (bookkeeping.web.11) are not ported. Row: docs/port/manifest/stubs/bookkeeping.csv.

import type {
  DeferredTaxSnapshot,
  DispositionsProposal,
} from "@/lib/bokslut/types";
import { PortStub } from "@/lib/port-stub";

/**
 * The K3 uppskjuten skatt of the year (BFNAR 2012:1 kap. 29): the temporary
 * differences it is computed from, the judgement whether the year's tax loss
 * is recognised (29.29), and differences entered by hand. Saving answers the
 * recalculated dispositions; the posting is the "Uppskjuten skatt" card.
 */
export function DeferredTaxCard(_props: {
  periodId: string;
  snapshot: DeferredTaxSnapshot;
  onSaved: (proposal: DispositionsProposal) => void;
}): never {
  throw new PortStub(
    "src/components/bookkeeping/year-end/DeferredTaxCard.tsx:DeferredTaxCard",
  );
}
