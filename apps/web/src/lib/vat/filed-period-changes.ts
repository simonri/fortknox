/**
 * Web copy of the shapes of Accounted's src/lib/vat/filed-period-changes.ts (vat.api.02): a filed momsdeklaration and what
 * moved in the books after it (GET /reports/vat-declaration/filings). The API's port is api/vat/filed_period_changes.py.
 */
import type { VatDeclarationRutor } from "@/types";
import type { VatFilingRecord } from "./filing-record";

type RutorChange = Partial<Record<keyof VatDeclarationRutor, number>>;

export interface VatFilingChange {
  /** Changes count from this instant: the end of the filed day, or the end of a later history import. */
  changed_after: string;
  /** Per ruta, the change since the filing, signed as filed (ruta49 positive = more moms att betala). */
  rutor_change: RutorChange;
  /** The verifikat behind the change, oldest first. */
  verifikat: {
    journal_entry_id: string;
    /** Series and number, e.g. A60. */
    voucher: string;
    entry_date: string;
    /** When it was posted, or when the rättelse was made. */
    changed_at: string;
    /** posted: a verifikat posted after the filing; rattelse: lines corrected inline; redated: moved across the period boundary. */
    kind: "posted" | "rattelse" | "redated";
    rutor_change: RutorChange;
  }[];
}

export type VatFilingRecordWithChange = VatFilingRecord & {
  changed_after_filing: VatFilingChange | null;
};
