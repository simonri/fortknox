// Web counterpart of Accounted's src/lib/invoices/credit-note-booked-ore.ts, for the refund dialog (invoicing.web.10).
import { fetchCreditNoteBookedOre } from "@/lib/invoices/detail-reads";
import { hasOreToRound } from "@/lib/invoices/rounding";

/**
 * The öresavrundning a kreditfaktura's own verifikat booked, as the refund door reads it
 * (api.invoices.credit_note_booked_ore), so the dialog and the door pay back the same figure. Only a kronor credit note
 * with öre in its total can have booked one; any other costs no read. Throws on a read error.
 */
export async function readCreditNoteBookedOre(creditNote: {
  id: string;
  total: number | string | null;
  currency?: string | null;
  journal_entry_id?: string | null;
}): Promise<number> {
  if (!creditNote.journal_entry_id || !hasOreToRound(creditNote)) return 0;
  const { data, error } = await fetchCreditNoteBookedOre(creditNote.id);
  if (error) throw new Error(error.message);
  if (typeof data?.booked_ore !== "number")
    throw new Error("booked öre missing from the answer");
  return data.booked_ore;
}
