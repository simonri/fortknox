import { markPortStub } from "@/lib/port-stub";
import type { FiscalPeriod } from "@/types";

/**
 * Stub of Accounted's src/components/bookkeeping/CreatePeriodDialog.tsx (bookkeeping.web.04), which the settings
 * fiscal-years manager (FiscalYearsManager, tenancy.web.01) opens to add a räkenskapsår: renders nothing until the
 * owner ports the dialog. Row: docs/port/manifest/stubs/tenancy.csv.
 */

interface Props {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  entryDate: string;
  periods: FiscalPeriod[];
  onCreated: () => void;
}

export default function CreatePeriodDialog(_props: Props) {
  markPortStub("src/components/bookkeeping/CreatePeriodDialog.tsx:default");
  return null;
}
