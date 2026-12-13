// Web copy of normalizeDate from Accounted's src/lib/documents/extract/fields.ts (documents), TS body unchanged, for the Inkorg's focus decision (lib/inkorg/decision.ts, documents.api.06); the rest of the file is server-side (services/api/src/api/documents/extract/fields.py).

const MONTHS: Record<string, number> = {
  januari: 1,
  februari: 2,
  mars: 3,
  april: 4,
  maj: 5,
  juni: 6,
  juli: 7,
  augusti: 8,
  september: 9,
  oktober: 10,
  november: 11,
  december: 12,
  jan: 1,
  feb: 2,
  mar: 3,
  apr: 4,
  jun: 6,
  jul: 7,
  aug: 8,
  sep: 9,
  okt: 10,
  nov: 11,
  dec: 12,
};

/** A calendar date as YYYY-MM-DD, or null when the parts do not form a real date. */
function isoDate(year: number, month: number, day: number): string | null {
  const date = new Date(Date.UTC(year, month - 1, day));
  if (
    date.getUTCFullYear() !== year ||
    date.getUTCMonth() !== month - 1 ||
    date.getUTCDate() !== day
  )
    return null;
  return date.toISOString().slice(0, 10);
}

/** ISO, compact (20260301), day first (1/3/2026, 01.03.2026) and Swedish month names (1 mars 2026). */
export function normalizeDate(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const s = raw.trim().toLowerCase();
  let m = s.match(/^(\d{4})-?(\d{2})-?(\d{2})(?:$|t)/);
  if (m) return isoDate(Number(m[1]), Number(m[2]), Number(m[3]));
  m = s.match(/^(\d{1,2})[./-](\d{1,2})[./-](\d{4})$/);
  if (m) return isoDate(Number(m[3]), Number(m[2]), Number(m[1]));
  m = s.match(/^(\d{1,2})\s+([a-zåäö]+)\.?\s+(\d{4})$/);
  if (m && MONTHS[m[2]])
    return isoDate(Number(m[3]), MONTHS[m[2]], Number(m[1]));
  return null;
}
