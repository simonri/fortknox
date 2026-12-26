import { describe, expect, it } from "vitest";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";
import {
  documentEvidenceReference,
  evidenceDocumentId,
  orderEvidenceCandidates,
} from "./signature-evidence";

const DOCUMENT_ID = "7c1f2a9e-3b4d-4e5f-9a6b-1c2d3e4f5a6b";

describe("signature evidence from the archive (PH 186)", () => {
  // That the signature route takes it: tests/annual_report/test_signature_pages.py (the schema is the API's).
  it("turns an archive document into a reference the signature route accepts", () => {
    const reference = documentEvidenceReference(DOCUMENT_ID);
    expect(reference).toBe(`document:${DOCUMENT_ID}`);
  });

  it("reads the document back from a document reference and nothing else", () => {
    expect(evidenceDocumentId(`document:${DOCUMENT_ID}`)).toBe(DOCUMENT_ID);
    expect(evidenceDocumentId(` document:${DOCUMENT_ID} `)).toBe(DOCUMENT_ID);
    expect(evidenceDocumentId("archive:AR-2026-001")).toBeNull();
    expect(evidenceDocumentId("document:")).toBeNull();
    expect(evidenceDocumentId("")).toBeNull();
  });

  it("lists documents typed as an årsredovisning first, then the latest upload first", () => {
    const ordered = orderEvidenceCandidates([
      {
        document_id: "receipt-old",
        created_at: "2027-02-01T10:00:00Z",
        doc_type: "receipt",
      },
      {
        document_id: "annual-old",
        created_at: "2026-03-01T10:00:00Z",
        doc_type: "annual_report",
      },
      {
        document_id: "untyped-new",
        created_at: "2027-03-05T16:00:00Z",
        doc_type: null,
      },
      {
        document_id: "annual-new",
        created_at: "2027-03-05T15:00:00Z",
        doc_type: "annual_report",
      },
    ]);
    expect(ordered.map((document) => document.document_id)).toEqual([
      "annual-new",
      "annual-old",
      "untyped-new",
      "receipt-old",
    ]);
  });

  it("has every string of the evidence picker in both locales", () => {
    const keys = [
      "signature_document_label",
      "signature_document_placeholder",
      "signature_document_empty",
      "signature_document_upload",
      "signature_document_uploading",
      "signature_document_upload_error",
      "signature_document_help",
      "signature_reference_label",
      "signature_evidence_hint",
    ];
    for (const key of keys) {
      expect(sv.annualReportSteps).toHaveProperty(key);
      expect(en.annualReportSteps).toHaveProperty(key);
    }
  });
});
