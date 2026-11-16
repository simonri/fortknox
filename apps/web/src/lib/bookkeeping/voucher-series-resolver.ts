import { PortStub } from "@/lib/port-stub";
import type { JournalEntrySourceType } from "@/types";

/**
 * Stub of Accounted's src/lib/bookkeeping/voucher-series-resolver.ts (bookkeeping.api.09), which the settings
 * voucher-series forms, the bookkeeping and salary sections (tenancy.web.01) read. VOUCHER_SERIES_PRESETS and
 * STANDARD_VOUCHER_SERIES_MAP are owner-value stubs (RULINGS ruling 1), copied verbatim and pinned by
 * apps/web/src/lib/settings/owner-value-stubs.test.ts; the functions throw until bookkeeping ports them. Row:
 * docs/port/manifest/stubs/tenancy.csv.
 */

export type VoucherSeriesMap = Partial<Record<JournalEntrySourceType, string>> &
  Record<string, string>;

export const VOUCHER_SERIES_PRESETS: ReadonlyArray<{
  letter: string;
  label: string;
}> = [
  { letter: "A", label: "Redovisning" },
  { letter: "B", label: "Kundfakturor" },
  { letter: "C", label: "Inbetalningar från kunder" },
  { letter: "D", label: "Leverantörsfakturor" },
  { letter: "E", label: "Utbetalningar till leverantörer" },
  { letter: "F", label: "Kassa" },
  { letter: "G", label: "Avskrivning" },
  { letter: "H", label: "Periodisering" },
  { letter: "I", label: "Bokslut" },
  { letter: "J", label: "Revisor" },
  { letter: "K", label: "Lön" },
  { letter: "L", label: "Kontantfaktura" },
  { letter: "M", label: "Momsrapport" },
];

/**
 * Company-defined series names, company_settings.voucher_series_labels:
 * {"L": "Lön"}. Keys are single uppercase letters, values non-empty names.
 */
export type VoucherSeriesLabels = Partial<Record<string, string>>;

export const STANDARD_VOUCHER_SERIES_MAP: Readonly<
  Record<JournalEntrySourceType, string>
> = {
  manual: "A",
  bank_transaction: "A",
  invoice_created: "B",
  credit_note: "B",
  reminder_fee: "B",
  invoice_paid: "C",
  invoice_cash_payment: "C",
  rot_rut_payout: "C",
  rot_rut_reclaim: "C",
  supplier_invoice_registered: "D",
  supplier_credit_note: "D",
  supplier_invoice_privately_paid: "D",
  supplier_invoice_paid: "E",
  supplier_invoice_cash_payment: "E",
  accrual: "H",
  year_end: "I",
  result_appropriation: "I",
  salary_payment: "K",
  webshop_order: "L",
  vat_settlement: "M",
  opening_balance: "A",
  currency_revaluation: "A",
  inbox_item: "A",
  import: "A",
  system: "A",
  storno: "A",
  correction: "A",
  stripe_payout: "A",
  expense_claim: "A",
  expense_payout: "A",
};

export function voucherSeriesLabel(
  _letter: string,
  _labels?: VoucherSeriesLabels | null,
): string {
  throw new PortStub(
    "src/lib/bookkeeping/voucher-series-resolver.ts:voucherSeriesLabel",
  );
}

export function buildVoucherSeriesOptions(
  _labels: VoucherSeriesLabels | null | undefined,
  _extraLetters: Iterable<unknown>,
): Array<{ letter: string; label: string }> {
  throw new PortStub(
    "src/lib/bookkeeping/voucher-series-resolver.ts:buildVoucherSeriesOptions",
  );
}

export function isStandardVoucherSeriesMap(
  _map: VoucherSeriesMap | null | undefined,
): boolean {
  throw new PortStub(
    "src/lib/bookkeeping/voucher-series-resolver.ts:isStandardVoucherSeriesMap",
  );
}

export function applyDefaultSeriesToMap(
  _currentMap: VoucherSeriesMap | null | undefined,
  _prevDefault: string,
  _nextDefault: string,
): VoucherSeriesMap {
  throw new PortStub(
    "src/lib/bookkeeping/voucher-series-resolver.ts:applyDefaultSeriesToMap",
  );
}

export function resolveDefaultSeriesForSource(
  _settings:
    | { default_voucher_series_per_source_type?: VoucherSeriesMap | null }
    | VoucherSeriesMap
    | null
    | undefined,
  _sourceType: JournalEntrySourceType,
): string {
  throw new PortStub(
    "src/lib/bookkeeping/voucher-series-resolver.ts:resolveDefaultSeriesForSource",
  );
}

/** Stub of formatVoucher, which BookDirectlyDialog (integrations_core.web.03) uses for its "Verifikation A12 skapad."
 *  toast. */
export function formatVoucher(_entry: {
  voucher_series?: string | null;
  voucher_number?: number | null;
}): string {
  throw new PortStub(
    "src/lib/bookkeeping/voucher-series-resolver.ts:formatVoucher",
  );
}
