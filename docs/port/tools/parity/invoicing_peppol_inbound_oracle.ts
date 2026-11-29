/**
 * Oracle for invoicing.api.09: the inbound UBL-JSON reader and the inbox extraction it feeds, run together over one
 * message (src/lib/invoices/peppol-inbound-ubl.ts parseUblJsonDocument, then
 * src/lib/invoices/peppol-inbox-delivery.ts peppolDocumentToExtraction on what it read). Recorded by
 * record_invoicing_api09.py into invoicing/peppol_inbound_extraction.expected.json.gz; the Python ports are
 * api.invoices.peppol_inbound_ubl.parse_ubl_json_document and api.invoices.peppol_inbox_delivery.peppol_document_to_extraction.
 */

import { parseUblJsonDocument } from "@/lib/invoices/peppol-inbound-ubl";
import { peppolDocumentToExtraction } from "@/lib/invoices/peppol-inbox-delivery";

export function readAndExtract(message: unknown): {
  document: unknown;
  extraction: unknown;
} {
  const document = parseUblJsonDocument(message);
  return {
    document,
    extraction: document ? peppolDocumentToExtraction(document) : null,
  };
}
