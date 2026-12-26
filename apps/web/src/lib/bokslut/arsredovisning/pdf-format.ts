const NBSP = String.fromCharCode(0x00a0);

/**
 * Whole kronor as the årsredovisning prints them (Accounted's
 * src/lib/bokslut/arsredovisning/pdf-format.ts formatPdfKronor; the server's
 * copy is api.annual_report.pdf_format): grouped with U+00A0 and signed with
 * an ASCII hyphen-minus, whatever separator the browser's ICU uses.
 */
export function formatPdfKronor(amount: number): string {
  const rounded = Math.round(amount);
  const grouped = Math.abs(rounded)
    .toLocaleString("sv-SE")
    .replace(/\s/g, NBSP);
  return rounded < 0 ? `-${grouped}` : grouped;
}
