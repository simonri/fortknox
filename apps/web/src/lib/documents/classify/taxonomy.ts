import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/documents/classify/taxonomy.ts isDocType (documents.api.01), which the invoice inbox
 * (InvoiceInboxWorkspace, integrations_core.web.04) reads to label the documents Arkiv routed away.
 */
export type DocType = string;

export function isDocType(_value: unknown): _value is DocType {
  throw new PortStub("src/lib/documents/classify/taxonomy.ts:isDocType");
}
