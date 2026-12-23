// Stub of Accounted's src/lib/bokslut/arsredovisning/signature-evidence.ts (closing.api.10) for the årsredovisning
// page (bookkeeping.delta.01): the functions throw (the archive picker's load lands in its failed state). Closing
// replaces it with its port. Row: docs/port/manifest/stubs/bookkeeping.csv.

import { PortStub } from "@/lib/port-stub";

/** The evidence reference for an archive document (the evidence_reference format). */
export function documentEvidenceReference(_documentId: string): string {
  throw new PortStub(
    "src/lib/bokslut/arsredovisning/signature-evidence.ts:documentEvidenceReference",
  );
}

/** The archive document a reference points at, or null for any other reference. */
export function evidenceDocumentId(_reference: string): string | null {
  throw new PortStub(
    "src/lib/bokslut/arsredovisning/signature-evidence.ts:evidenceDocumentId",
  );
}

export interface EvidenceCandidate {
  document_id: string;
  created_at: string;
  doc_type: string | null;
}

/** Archive documents for the picker: the ones typed as an årsredovisning first, then the latest upload first. */
export function orderEvidenceCandidates<T extends EvidenceCandidate>(
  _documents: readonly T[],
): T[] {
  throw new PortStub(
    "src/lib/bokslut/arsredovisning/signature-evidence.ts:orderEvidenceCandidates",
  );
}
