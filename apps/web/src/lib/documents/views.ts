import type { Reading } from "@/lib/arkiv/questions";
import type { FieldDef } from "@/lib/documents/extract/schemas";

/**
 * What the document routes the Arkiv pages read answer, as their TS route files in Accounted typed it
 * (src/app/api/documents/[id]/{pipeline,extraction,text}/route.ts); the API's own port is api.documents.endpoints.
 */
export type PipelineStage =
  | "reading"
  | "classifying"
  | "landing"
  | "landed"
  | "failed";
export type StepState = "none" | "queued" | "running" | "done" | "failed";
export type LandingKind =
  | "underlag"
  | "agreement"
  | "authority"
  | "document"
  | "review"
  | "held";

export interface PipelineView {
  document_id: string;
  file_name: string;
  title: string;
  doc_type: string | null;
  admission_state: string;
  stage: PipelineStage;
  steps: Record<"read" | "classify" | "extract" | "derive", StepState>;
  landed: {
    kind: LandingKind;
    href: string;
    label: string | null;
    matched: boolean;
  } | null;
  error: string | null;
}

/** One field of a stored record. */
export interface ExtractedField {
  /** As printed, or as a person typed it. */
  value: string | number | null;
  /** Canonical form for comparison and use: ISO date, number, ten-digit organisation number, collapsed text. */
  normalized: string | number | null;
  page: number | null;
  quote: string | null;
  bbox: { x0: number; y0: number; x1: number; y1: number } | null;
  confidence: number;
  method: "consensus" | "single_reading" | "human";
  /** What each model reading said, kept for review and audit. */
  readings: Reading[];
}

export type Payload = Record<string, ExtractedField>;

/** A check a settled field failed; the name is a message key under arkiv.checks. */
export interface CheckFailure {
  check: string;
  field: string;
}

export interface ExtractionView {
  extraction_id: string;
  document_id: string;
  schema_type: string;
  schema_version: number;
  pass: "consensus" | "human";
  payload: Payload;
  validation: CheckFailure[];
  review_fields: string[];
  fields: FieldDef[];
  created_at: string;
}

export interface DocumentTextView {
  document_id: string;
  page_count: number | null;
  pages: Array<{ page_no: number; text: string; reader: string }>;
  truncated: boolean;
}
