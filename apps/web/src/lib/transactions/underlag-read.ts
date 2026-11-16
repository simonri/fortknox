/**
 * Typed stub of Accounted's src/lib/transactions/underlag-read.ts (banking.api.09): the UnderlagFacts type
 * useDocumentExtraction (web_shell.web.03) returns, copied verbatim. Types only, nothing to throw; the banking module
 * replaces this file with the full port (readUnderlagFacts) and closes its row in stubs/web_shell.csv.
 */

/**
 * What a person needs off an underlag to book its transaction: who, when,
 * how much, how much of it is moms and at which rate. Read from an
 * extraction (the inbox's, or the document's own), tolerating the shapes
 * older extractions have.
 */
export interface UnderlagFacts {
  supplier: string | null;
  date: string | null;
  total: number | null;
  subtotal: number | null;
  vat_amount: number | null;
  /**
   * The one Swedish rate (25, 12 or 6) the underlag charges moms at; null
   * when it charges none, several, or a rate that is not Swedish.
   */
  vat_rate: number | null;
  currency: string | null;
  kind: string | null;
}
