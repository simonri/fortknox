/**
 * Stub of INBOX_UPLOAD_ACCEPT from Accounted's src/lib/documents/upload-types.ts (documents.api.03, whose port is
 * apps/web/src/lib/documents/upload-types.ts at the previous pin), with its head value: pickerAccept(INBOX_UPLOAD_TYPES)
 * over head's EXTENSION_TYPES, which offers PDFs and photos and leaves HEIC/HEIF out of the picker (iOS Safari then
 * transcodes a photo-library pick to JPEG). documents brings upload-types.ts to the pin, exports it from there and
 * deletes this file.
 */

/** The input `accept` attribute for every picker whose file goes to the inbox upload. */
export const INBOX_UPLOAD_ACCEPT = ".pdf,.jpg,.jpeg,.png,.webp";
