/**
 * Web copy of Accounted's src/lib/errors/refusal.ts (platform.api.04), in part: the FieldIssue type, which
 * lib/bookkeeping/voucher-line-vat-code.ts reads (bookkeeping.delta.06). The server-side port is
 * services/api/src/api/common/refusal.py.
 */
/** One field at fault, with its reason in both languages. */
export interface FieldIssue {
  /** Dotted path of the argument, e.g. `vacation_days_per_year` or `items.0`. */
  field: string;
  /** The reason in English (message_en). */
  en: string;
  /** The reason in Swedish (message_sv). */
  sv: string;
}
