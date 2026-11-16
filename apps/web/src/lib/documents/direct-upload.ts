import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/documents/direct-upload.ts uploadViaSignedUrl (documents.api.02), the inbox's path for
 * a file over the hosted body limit (InvoiceInboxWorkspace, integrations_core.web.04). The reservation, storage PUT
 * and completion go through the documents module's routes, so it ports this with them.
 */
export interface DirectUploadOptions {
  matchedTransactionId?: string | null;
  skipExtraction?: boolean;
  fetchImpl?: typeof fetch;
}

export async function uploadViaSignedUrl(
  _file: File,
  _options: DirectUploadOptions = {},
): Promise<Response> {
  throw new PortStub("src/lib/documents/direct-upload.ts:uploadViaSignedUrl");
}
