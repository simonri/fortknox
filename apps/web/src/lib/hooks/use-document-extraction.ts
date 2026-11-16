/**
 * The ExtractionStatus type of Accounted's src/lib/hooks/use-document-extraction.ts, which ExtractionStatus
 * (web_shell.web.02) renders. The polling hook itself (over documents' extraction-status endpoint and the
 * transactions underlag types) lands in this file with web_shell.web.03.
 */
export type ExtractionStatus =
  | "idle"
  | "running"
  | "succeeded"
  | "failed"
  | "unsupported"
  | "disabled";
