import { markPortStub, PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/skatteverket/manual-verifikat-prefill.ts (skatteverket.api.06): the "Skapa verifikat
 * manuellt" deep-link contract the verifikat list page (bookkeeping.web.01) consumes. SkattekontoBookDialog stages
 * the row in sessionStorage and navigates to /bookkeeping?skv_tx=<id>; the page takes the payload single-use.
 *
 * takeSkvManualPrefill must not throw: the page calls it from an effect whenever `skv_tx` is in the URL, and
 * Accounted degrades a missing payload to the plain list. Until the skatteverket module lands nothing stages a
 * payload, so the stub returns null, which is what the real function returns for a missing one. buildSkvPrefillLines
 * is only reached with a payload in hand, so it throws.
 */

/** The BAS account for skattekontot. */
export const SKATTEKONTO_ACCOUNT = "1630";

export interface SkvManualPrefill {
  transactionId: string;
  /** transaktionsdatum, YYYY-MM-DD */
  date: string;
  /** transaktionstext */
  text: string;
  /** belopp_skatteverket: positive = money into skattekontot */
  amount: number;
}

/** Structurally compatible with the journal form's FormLine. */
export interface SkvPrefillLine {
  account_number: string;
  debit_amount: string;
  credit_amount: string;
  line_description: string;
}

/**
 * Consume (single-use) the staged payload for the given skv_tx URL param.
 * Returns null when the id is malformed or the stored payload is missing,
 * mismatched or invalid; the caller then degrades to the plain list.
 */
export function takeSkvManualPrefill(
  _rawId: string | null,
): SkvManualPrefill | null {
  markPortStub(
    "src/lib/skatteverket/manual-verifikat-prefill.ts:takeSkvManualPrefill",
  );
  return null;
}

export function buildSkvPrefillLines(
  _prefill: SkvManualPrefill,
): SkvPrefillLine[] {
  throw new PortStub(
    "src/lib/skatteverket/manual-verifikat-prefill.ts:buildSkvPrefillLines",
  );
}
