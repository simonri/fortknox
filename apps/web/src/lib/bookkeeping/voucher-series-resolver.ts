import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bookkeeping/voucher-series-resolver.ts formatVoucher (bookkeeping.api.09), which
 * BookDirectlyDialog (integrations_core.web.03) uses for its "Verifikation A12 skapad." toast.
 */
export function formatVoucher(_entry: {
  voucher_series?: string | null;
  voucher_number?: number | null;
}): string {
  throw new PortStub(
    "src/lib/bookkeeping/voucher-series-resolver.ts:formatVoucher",
  );
}
