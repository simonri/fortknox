import type { JournalEntrySourceType } from "@/types";

/**
 * Port of Accounted's src/lib/bookkeeping/voucher-series-resolver.ts (bookkeeping.api.09; ported whole, replacing
 * the tenancy.web.01 and integrations_core.web.03 stubs). The server-side twin is
 * services/api/src/api/bookkeeping/voucher_series_resolver.py.
 *
 * Voucher series resolver: pure helpers for mapping journal_entries.source_type
 * to a default voucher_series per company_settings, formatting voucher labels
 * for display, and parsing them back.
 *
 * Source-type → series mapping lives in
 *   company_settings.default_voucher_series_per_source_type (JSONB).
 *
 * Defaults to 'A' when:
 *   - the settings row is null/undefined
 *   - the JSONB is missing the source_type key
 *   - the configured value is not a single uppercase letter A-Z
 *
 * These functions are pure; no I/O.
 */

export type VoucherSeriesMap = Partial<Record<JournalEntrySourceType, string>> &
  Record<string, string>;

const SERIES_LETTER_RE = /^[A-Z]$/;

/**
 * The conventional Swedish verifikationsserier and what each one is for.
 *
 * The letters are NOT prescribed by law: BFL 5 kap. 7 § only requires an
 * unbroken, systematically ordered numbering within each series. This list is
 * Fortnox's, taken verbatim from their Systemdokumentation, because Fortnox is
 * the system most companies migrate from and an imported ledger should keep its
 * meaning. The labels are bookkeeping-domain terms that stay Swedish in both
 * locales.
 */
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

/**
 * Display name for a series letter: the company's own name first, the Swedish
 * preset second, empty when neither exists. The ONLY place that decides what a
 * letter is called.
 */
export function voucherSeriesLabel(
  letter: string,
  labels?: VoucherSeriesLabels | null,
): string {
  const custom = labels?.[letter];
  if (typeof custom === "string" && custom.trim().length > 0)
    return custom.trim();
  const match = VOUCHER_SERIES_PRESETS.find((p) => p.letter === letter);
  return match ? match.label : "";
}

/**
 * The closed list every series picker offers: the presets in their fixed
 * order, then every other letter the company already uses or has named,
 * deduplicated and sorted. Each entry carries the display name resolved by
 * voucherSeriesLabel, so a custom name overrides a preset in place.
 *
 * `extraLetters` may hold anything; only single uppercase letters survive, so
 * an empty string, null or a typo never becomes an option (BFNAR 2013:2 p.
 * 9.2-9.15 wants the series in use enumerated in the systemdokumentation).
 */
export function buildVoucherSeriesOptions(
  labels: VoucherSeriesLabels | null | undefined,
  extraLetters: Iterable<unknown>,
): Array<{ letter: string; label: string }> {
  const seen = new Set(VOUCHER_SERIES_PRESETS.map((p) => p.letter));
  const extras = new Set<string>();
  const consider = (value: unknown) => {
    if (
      typeof value === "string" &&
      SERIES_LETTER_RE.test(value) &&
      !seen.has(value)
    ) {
      extras.add(value);
    }
  };
  for (const value of extraLetters) consider(value);
  for (const key of Object.keys(labels ?? {})) consider(key);
  return [
    ...VOUCHER_SERIES_PRESETS.map((p) => ({
      letter: p.letter,
      label: voucherSeriesLabel(p.letter, labels),
    })),
    ...Array.from(extras)
      .sort()
      .map((letter) => ({ letter, label: voucherSeriesLabel(letter, labels) })),
  ];
}

/**
 * The series layout a new company starts with, and what "Använd
 * standarduppsättningen" under Inställningar > Bokföring fills in for an
 * existing one. The DB column default is this map verbatim. Exhaustive over
 * JournalEntrySourceType on purpose: a new source type fails to compile until
 * it has a letter here. resolveDefaultSeriesForSource never reads this map.
 */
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

/**
 * True when `map` assigns every source type exactly the standard letter.
 * Extra keys are ignored.
 */
export function isStandardVoucherSeriesMap(
  map: VoucherSeriesMap | null | undefined,
): boolean {
  if (!map || typeof map !== "object") return false;
  return (
    Object.keys(STANDARD_VOUCHER_SERIES_MAP) as JournalEntrySourceType[]
  ).every(
    (sourceType) => map[sourceType] === STANDARD_VOUCHER_SERIES_MAP[sourceType],
  );
}

/**
 * Resolve the default voucher_series letter for a given source_type from a
 * company_settings row (or the bare per-source map). Returns 'A' as a safe
 * fallback when no mapping is configured for that source_type.
 */
export function resolveDefaultSeriesForSource(
  settings:
    | { default_voucher_series_per_source_type?: VoucherSeriesMap | null }
    | VoucherSeriesMap
    | null
    | undefined,
  sourceType: JournalEntrySourceType,
): string {
  if (!settings) return "A";

  const raw = settings as {
    default_voucher_series_per_source_type?: VoucherSeriesMap | null;
  } & VoucherSeriesMap;
  const mapCandidate =
    raw.default_voucher_series_per_source_type !== undefined
      ? raw.default_voucher_series_per_source_type
      : (settings as VoucherSeriesMap);

  if (!mapCandidate || typeof mapCandidate !== "object") return "A";

  const value = (mapCandidate as VoucherSeriesMap)[sourceType];
  if (typeof value === "string" && SERIES_LETTER_RE.test(value)) {
    return value;
  }
  return "A";
}

/**
 * Propagate a change to the global default voucher series across the
 * per-source-type map. Source types still following the previous default move
 * to the new default; explicit overrides are preserved. Pure; returns the next
 * map (input is not mutated).
 */
export function applyDefaultSeriesToMap(
  currentMap: VoucherSeriesMap | null | undefined,
  prevDefault: string,
  nextDefault: string,
): VoucherSeriesMap {
  const out: VoucherSeriesMap = {};
  for (const [key, value] of Object.entries(currentMap || {})) {
    out[key] = value === prevDefault ? nextDefault : value;
  }
  return out;
}

/**
 * Format a voucher (series + number) for UI display. Returns "-" when the
 * voucher number is null or 0 (a draft that has not been committed yet).
 * Lifts the series to uppercase; falls back to 'A' when it is null/empty.
 */
export function formatVoucher(entry: {
  voucher_series?: string | null;
  voucher_number?: number | null;
}): string {
  if (entry.voucher_number == null || entry.voucher_number === 0) {
    return "-";
  }
  const series =
    entry.voucher_series && typeof entry.voucher_series === "string"
      ? entry.voucher_series.toUpperCase()
      : "A";
  return `${series}${entry.voucher_number}`;
}

/**
 * Parse a formatted voucher label back into its parts: a single letter followed
 * by a positive integer, optionally separated by one space or hyphen ("A209",
 * "a 209", "A-209"). Null when the input does not match.
 */
export function parseVoucher(
  formatted: string,
): { series: string; number: number } | null {
  if (typeof formatted !== "string") return null;
  const trimmed = formatted.trim().toUpperCase();
  const match = trimmed.match(/^([A-Z])[ -]?(\d+)$/);
  if (!match) return null;
  const number = Number.parseInt(match[2], 10);
  if (!Number.isFinite(number) || number <= 0) return null;
  return { series: match[1], number };
}
