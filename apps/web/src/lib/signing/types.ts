// Port of Accounted's src/lib/signing/types.ts. Web copy of the limits the signing forms check (services/api has
// api/signing/types.py); the shapes a reader gets are in lib/signing/requests.ts.

export const SIGNING_DEFAULT_TTL_DAYS = 14;
export const SIGNING_MAX_TTL_DAYS = 90;
/** A document sent for signing has at most this many signers. */
export const SIGNING_MAX_SIGNERS = 5;
export const SIGNING_TITLE_MAX = 200;
export const SIGNING_MESSAGE_MAX = 1000;
export const SIGNING_NAME_MAX = 200;
export const SIGNING_DECLINE_REASON_MAX = 500;
/** The largest PDF that can be sent for signing (the signer's page loads it whole). */
export const SIGNING_MAX_DOCUMENT_BYTES = 10 * 1024 * 1024;
