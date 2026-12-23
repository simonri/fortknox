/**
 * Oracle for bookkeeping.api.12: lib/core/documents/document-service.ts' pure exports over byte arrays (JSON can carry
 * no ArrayBuffer, so bytes travel as arrays of numbers), storage-proxy.ts' URL helpers under a given storage and app
 * origin (they read process.env), lib/packs' packToLibraryRow over the loaded catalogue, and the documents-owned values
 * bookkeeping copied as stubs (RULINGS 2026-11-15 ruling 1). Recorded by
 * docs/port/tools/parity/record_bookkeeping_api12.py.
 */

import {
  buildDocumentStoragePath,
  detectFileMagic,
  isArchivedForOwnJournalEntry,
  resolveStoredMimeType,
  validateDocumentFile,
  validateDocumentMagicBytes,
} from "@/lib/core/documents/document-service";
import {
  documentKeyFromProxyPath,
  inlineSafeMimeType,
  resolveUpstreamStorageUrl,
  storageTokenFromAuthorization,
  toSameOriginStorageRequest,
} from "@/lib/core/documents/storage-proxy";
import { DOCUMENT_DELETE_REFUSALS } from "@/lib/documents/deletion";
import {
  ALLOWED_DOCUMENT_TYPES,
  OFFICE_DOCUMENT_TYPES,
} from "@/lib/documents/upload-types";
import { loadPacks, packToLibraryRow, sortPacks } from "@/lib/packs/load";

function buffer(bytes: number[]): ArrayBuffer {
  return Uint8Array.from(bytes).buffer as ArrayBuffer;
}

export function magic(bytes: number[]): string | null {
  return detectFileMagic(Uint8Array.from(bytes));
}

export function validate(
  bytes: number[],
  declared: string,
  allowImageTypeMismatch: boolean,
): string | null {
  return validateDocumentMagicBytes(buffer(bytes), declared, {
    allowImageTypeMismatch,
  });
}

export function stored(
  bytes: number[],
  declared: string | undefined,
): string | null {
  return resolveStoredMimeType(buffer(bytes), declared);
}

export function storagePath(
  companyId: string,
  userId: string,
  fileName: string,
  timestamp: number,
): string {
  return buildDocumentStoragePath(companyId, userId, fileName, timestamp);
}

export function fileCheck(
  size: number,
  type: string | undefined,
): string | null {
  return validateDocumentFile({ size, type });
}

export async function ownJournalEntry(
  companyId: string,
  row: { id: string; journal_entry_id: string | null; sha256_hash: string },
): Promise<boolean> {
  return isArchivedForOwnJournalEntry(companyId, row);
}

function withEnv<T>(storage: string, app: string, run: () => T): T {
  const saved = [
    process.env.NEXT_PUBLIC_SUPABASE_URL,
    process.env.NEXT_PUBLIC_APP_URL,
  ];
  process.env.NEXT_PUBLIC_SUPABASE_URL = storage;
  process.env.NEXT_PUBLIC_APP_URL = app;
  try {
    return run();
  } finally {
    process.env.NEXT_PUBLIC_SUPABASE_URL = saved[0];
    process.env.NEXT_PUBLIC_APP_URL = saved[1];
  }
}

export function resolveUpstream(
  storage: string,
  objectPath: string,
  query: string,
  token: string | null,
): unknown {
  return withEnv(storage, "", () =>
    resolveUpstreamStorageUrl(objectPath, new URLSearchParams(query), token),
  );
}

export function sameOrigin(
  storage: string,
  app: string,
  signedUrl: string,
): unknown {
  return withEnv(storage, app, () =>
    toSameOriginStorageRequest(signedUrl, app),
  );
}

export function headerToken(header: string | null): string | null {
  return storageTokenFromAuthorization(header);
}

export function inlineSafe(mime: string | null): string | null {
  return inlineSafeMimeType(mime);
}

export function proxyKey(objectPath: string): string | null {
  return documentKeyFromProxyPath(objectPath);
}

export function packRows(): unknown {
  const { packs, errors } = loadPacks(process.cwd());
  return {
    errors,
    rows: sortPacks(packs).map((p) => [
      p.pack.meta.slug,
      packToLibraryRow(p.pack),
    ]),
  };
}

export function ownerValues(): Record<string, unknown> {
  return {
    ALLOWED_DOCUMENT_TYPES: [...ALLOWED_DOCUMENT_TYPES],
    OFFICE_DOCUMENT_TYPES: [...OFFICE_DOCUMENT_TYPES],
    DOC_DELETE_LINKED_CODE: DOCUMENT_DELETE_REFUSALS.verifikat.code,
  };
}
