import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/arkiv/questions.ts (arkiv.api.02): the questions Arkiv has about a document, which the
 * invoice inbox (InvoiceInboxWorkspace, integrations_core.web.04) asks in its rail. The shapes are the TS's; Reading,
 * FindingKind and DocType (documents' and arkiv's) stay opaque until their owners port them.
 */
type Reading = unknown;
type FindingKind = string;
type DocType = string;

export interface ReviewDocument {
  document_id: string;
  file_name: string;
  title: string;
  created_at: string;
  page_count: number | null;
  doc_type: string | null;
  confidence: number | null;
  relevance: string | null;
  relevance_reason: string | null;
  addressed_to: string | null;
  summary: string | null;
  suggested_type: string | null;
}

export interface FieldQuestion {
  field: string;
  check: string | null;
  readings: Reading[];
}

export interface FieldReviewDocument {
  document_id: string;
  file_name: string;
  title: string;
  created_at: string;
  page_count: number | null;
  doc_type: string | null;
  schema_type: string;
  review_fields: string[];
  questions: FieldQuestion[];
}

export interface ReviewData {
  held: ReviewDocument[];
  unclassified: ReviewDocument[];
  fields: FieldReviewDocument[];
}

export interface QuestionFinding {
  finding_id: string;
  kind: FindingKind;
  subject_id: string | null;
  detail: Record<string, unknown>;
}

export type ArkivQuestion =
  | { id: string; kind: "held"; document: ReviewDocument }
  | {
      id: string;
      kind: "type";
      document: ReviewDocument;
      proposed: DocType | null;
    }
  | {
      id: string;
      kind: "field";
      document: FieldReviewDocument;
      field: string;
      check: string | null;
      readings: Reading[];
      remaining: number;
    }
  | { id: string; kind: "finding"; finding: QuestionFinding };

export function questionsFrom(
  _review: ReviewData | null,
  _findings: QuestionFinding[] | null,
): ArkivQuestion[] {
  throw new PortStub("src/lib/arkiv/questions.ts:questionsFrom");
}

export function questionForDocument(
  _questions: ArkivQuestion[],
  _documentId: string,
): ArkivQuestion | null {
  throw new PortStub("src/lib/arkiv/questions.ts:questionForDocument");
}
