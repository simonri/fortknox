/**
 * Browser half of Accounted's src/lib/bookkeeping/counterparty-templates.ts (bookkeeping.api.04): the display
 * formatter the settings counterparty templates panel (CounterpartyTemplatesPanel) and BookDirectlyDialog render
 * learned counterparty names with. The matcher, the MappingResult builders and the learning path are the API's
 * (services/api/src/api/bookkeeping/counterparty_templates.py, which carries the same function).
 */

/** Swedish company suffixes that should be uppercased */
const UPPER_SUFFIXES = new Set(["ab", "hb", "kb", "ek", "ef", "uf"]);

/**
 * Capitalize a normalized counterparty name for display.
 * "telia sverige ab" → "Telia Sverige AB"
 */
export function formatCounterpartyName(name: string): string {
  return name
    .split(" ")
    .map((w) =>
      UPPER_SUFFIXES.has(w)
        ? w.toUpperCase()
        : w.charAt(0).toUpperCase() + w.slice(1),
    )
    .join(" ");
}
