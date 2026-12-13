import type { PacedUploadOptions } from "@/lib/documents/upload-pacing";
import type { ErrorLocale } from "@/lib/errors/get-error-message";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/inkorg/attach-underlag.ts (documents.web.02, part 2), with its types and
 * signatures, for use-attach-underlag (ported early by part 1): it never throws; the upload answers a failure with no
 * message, so nothing is linked, and each call marks itself. The part that ports the module replaces this file.
 */
export interface UploadDuplicate {
  receivedAt: string | null;
  state: "booked" | "arkiv" | "inbox";
}

export type UploadOutcome =
  | { ok: true; itemId: string; duplicateOf?: UploadDuplicate }
  | { ok: false; reason: "too_large"; size: number }
  | { ok: false; reason: "failed"; message: string; limited?: boolean };

const SOURCE = "src/components/inkorg/attach-underlag.ts";

export async function uploadToInbox(
  _original: File,
  _locale: ErrorLocale,
  _pacing: PacedUploadOptions = {},
): Promise<UploadOutcome> {
  markPortStub(`${SOURCE}:uploadToInbox`);
  return { ok: false, reason: "failed", message: "" };
}

export function matchToPurchase(
  _itemId: string,
  _transactionId: string,
  _confirmed = false,
): Promise<Response> {
  markPortStub(`${SOURCE}:matchToPurchase`);
  return Promise.resolve(new Response(null, { status: 501 }));
}

export async function failureCode(_res: Response): Promise<string | null> {
  markPortStub(`${SOURCE}:failureCode`);
  return null;
}

export function releaseFromPurchase(_itemId: string): Promise<Response> {
  markPortStub(`${SOURCE}:releaseFromPurchase`);
  return Promise.resolve(new Response(null, { status: 501 }));
}
