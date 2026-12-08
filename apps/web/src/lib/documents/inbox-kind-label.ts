import type { InboxDocumentKind } from "@/lib/documents/inbox-kind";

/**
 * Stub of isOwnIssuedInvoice and inboxKindLabelKey from Accounted's src/lib/documents/inbox-kind.ts
 * (documents.api.03, whose port is apps/web/src/lib/documents/inbox-kind.ts at the previous pin), with their TS
 * bodies; the reading's shape is typed by the fields they read (head's InboxKindSource gains sellerIsOwnCompany and
 * supplier). documents brings inbox-kind.ts to the pin (resolveInboxKind then answers 'other' for the company's own
 * invoice too), exports these from it and deletes this file.
 */
type OwnInvoiceReading = {
  documentKind?: string | null;
  sellerIsOwnCompany?: boolean | null;
  supplier?: { name?: string | null } | null;
} | null;

/**
 * Whether the reading is of the company's own sales invoice: the reader found
 * the company itself as the seller of an invoice or a credit note
 * (stripOwnCompanyAsSupplier, crm#1830). Not a purchase: no supplier invoice,
 * no cost category, no one-click booking. It stops counting the moment a
 * person says otherwise, by naming a seller on it or by typing the document
 * (either write moves documentKind off 'other' or fills the name), so a
 * reading that took the buyer's block for the seller is put right by hand.
 */
export function isOwnIssuedInvoice(
  extracted: OwnInvoiceReading | Record<string, unknown> | undefined,
): boolean {
  const data = (extracted ?? null) as OwnInvoiceReading;
  if (
    // biome-ignore lint/complexity/useOptionalChain: kept as Accounted wrote it
    !data ||
    data.sellerIsOwnCompany !== true ||
    data.documentKind !== "other"
  )
    return false;
  const name = data.supplier?.name;
  return !(typeof name === "string" && name.trim() !== "");
}

/** The label key of an item's kind: the company's own invoice says so, everything else is its kind. */
export function inboxKindLabelKey(
  kind: InboxDocumentKind | null,
  extracted: OwnInvoiceReading | Record<string, unknown> | undefined,
): `doc_kind_${InboxDocumentKind | "own_invoice"}` | null {
  if (isOwnIssuedInvoice(extracted)) return "doc_kind_own_invoice";
  return kind ? `doc_kind_${kind}` : null;
}
