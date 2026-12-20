/**
 * UpdateInboxItemFieldsSchema of Accounted's src/lib/documents/inbox-item-actions.ts (documents.api.02, whose server
 * port is services/api/src/api/documents/inbox_item_actions.py), copied to the web by documents.api.06: the Inkorg's
 * field panel (lib/inkorg/fields.ts) builds the body of the item's field correction in this shape. The rest of the
 * file is server code.
 */
import { z } from "zod";
import { INBOX_DOCUMENT_KINDS } from "@/lib/documents/inbox-kind";

// ---------------------------------------------------------------------------
// Correct the reading's fields
// ---------------------------------------------------------------------------

const NullableString = z.string().trim().max(500).nullable();
const NullableDate = z
  .string()
  .regex(
    /^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$/,
    "Invalid date: expected YYYY-MM-DD",
  )
  // Catch impossible calendar dates like 2026-02-30 that pass the regex.
  .refine((v) => !Number.isNaN(Date.parse(v)), "Invalid calendar date")
  .nullable();
const NullableNumber = z.number().nullable();

/**
 * The scalar fields a person corrects by hand. Line items and the VAT
 * breakdown stay with the reading and survive the merge.
 */
export const UpdateInboxItemFieldsSchema = z.object({
  // What the document is, as a person decides it: a reading that took a
  // normal invoice for a credit note (or the reverse) is corrected here.
  // Negative totals still read as a credit note until they are corrected.
  documentKind: z.enum(INBOX_DOCUMENT_KINDS).nullable().optional(),
  supplier: z
    .object({
      name: NullableString,
      orgNumber: NullableString,
      vatNumber: NullableString,
      address: NullableString,
      bankgiro: NullableString,
      plusgiro: NullableString,
    })
    .partial()
    .optional(),
  invoice: z
    .object({
      invoiceNumber: NullableString,
      invoiceDate: NullableDate,
      dueDate: NullableDate,
      paymentReference: NullableString,
      // On a credit note: the invoice number it credits (issue #2980).
      creditedInvoiceNumber: NullableString,
      // ISO 4217: a loose string would flow into the supplier invoice and
      // produce a faktura with an invalid currency (ML 17 kap 24 § p.9).
      currency: z
        .string()
        .regex(/^[A-Z]{3}$/, "Currency must be a 3-letter ISO 4217 code"),
    })
    .partial()
    .optional(),
  totals: z
    .object({
      subtotal: NullableNumber,
      vatAmount: NullableNumber,
      total: NullableNumber,
    })
    .partial()
    .optional(),
});

export type UpdateInboxItemFieldsInput = z.infer<
  typeof UpdateInboxItemFieldsSchema
>;
