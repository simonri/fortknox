"use client";

import type { ManualAccrualEntry } from "@/lib/bokslut/accruals/manual-items";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/bookkeeping/year-end/ManualAccrualsEditor.tsx (bookkeeping.web.11), with its
 * export and props: the template buttons and the editable rows of the manual periodiseringar, shared by the bokslut
 * wizard's Periodiseringar step and the periodisering page. The page renders it only on its manual step, so the stub
 * throws there (the page boundary) and bookkeeping.web.11 replaces this file with the port.
 */
export interface ManualAccrualsEditorProps {
  entries: ManualAccrualEntry[];
  onChange: (entries: ManualAccrualEntry[]) => void;
}

export function ManualAccrualsEditor(_props: ManualAccrualsEditorProps): never {
  throw new PortStub(
    "src/components/bookkeeping/year-end/ManualAccrualsEditor.tsx:ManualAccrualsEditor",
  );
}
