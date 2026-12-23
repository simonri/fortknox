import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * The letters the verifikat list's series filter offers (crm#1680).
 *
 * The filter used to offer a fixed A-G, while a company's ledger can hold
 * any letter A-Z: an imported ledger keeps its own layout (J webshop, L lön,
 * M moms, N samlingsverifikat), and the standard set itself puts periodisering,
 * bokslut, lön and moms in H, I, K and M. The list API filters on one letter
 * A-Z (app/api/bookkeeping/journal-entries `series`), so this offers every
 * single-letter series the company has numbered vouchers in
 * (voucher_sequences), sorted. Other series shapes an import can carry
 * ('A_IM', '1') are left out: the API would ignore them and show every series.
 *
 * `used` null means the series could not be read: then every letter the API
 * accepts is offered rather than none. The active filter always stays an
 * option, so a selection never disappears from its own dropdown.
 *
 * Fortknox: web copy of Accounted's src/lib/bookkeeping/series-filter-letters.ts at the f55bc8614 pin, for
 * use-series-filter-letters.ts.
 */

const SERIES_LETTER_RE = /^[A-Z]$/;

export const ALL_SERIES_LETTERS: readonly string[] = Array.from(
  { length: 26 },
  (_, i) => String.fromCharCode(65 + i),
);

export function seriesFilterLetters(
  used: Iterable<unknown> | null,
  active?: string | null,
): string[] {
  const letters = new Set<string>(used === null ? ALL_SERIES_LETTERS : []);
  const consider = (value: unknown) => {
    if (typeof value !== "string") return;
    const letter = value.trim();
    if (SERIES_LETTER_RE.test(letter)) letters.add(letter);
  };
  if (used !== null) for (const value of used) consider(value);
  consider(active);
  return Array.from(letters).sort();
}

/**
 * Every series the company has numbered vouchers in. Fortknox reads GET /bookkeeping/voucher-sequences (the active
 * company's voucher_sequences rows) where Accounted read the table with the browser Supabase client; a failed read
 * throws, as the Supabase error did.
 */
export async function readSeriesInUse(): Promise<Array<string | null>> {
  const res = await apiFetch("/bookkeeping/voucher-sequences");
  if (!res.ok) throw new Error(`voucher-sequences ${res.status}`);
  const { data } = (await res.json()) as {
    data?: Array<{ voucher_series: string | null }>;
  };
  return (data ?? []).map((row) => row.voucher_series);
}
