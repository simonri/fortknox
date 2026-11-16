import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bookkeeping/validate-period-duration.ts (bookkeeping.api.08) parseDateParts, which the
 * settings first-period editor (FiscalPeriodEditor, tenancy.web.01) calls; bookkeeping replaces it with the port. Row:
 * docs/port/manifest/stubs/tenancy.csv.
 */
export function parseDateParts(_dateStr: string): {
  year: number;
  month: number;
  day: number;
} {
  throw new PortStub(
    "src/lib/bookkeeping/validate-period-duration.ts:parseDateParts",
  );
}
