// Types-only stub of Accounted's src/lib/bokslut/arsredovisning/signature-service.ts (closing.api.03): the
// SignatureRequest row the årsredovisning page (bookkeeping.web.02) lists. Closing replaces it with its port. Row: docs/port/manifest/stubs/bookkeeping.csv.

export interface SignatureRequest {
  id: string;
  user_id: string | null;
  company_id: string;
  fiscal_period_id: string;
  role: string;
  signer_name: string;
  status: "pending" | "signed" | "declined";
  signed_at: string | null;
  created_at: string;
  updated_at: string;
  annual_report_version_id: string | null;
  signing_method:
    | "paper_original"
    | "advanced_e_signature"
    | "bankid"
    | "bolagsverket"
    | null;
  evidence_reference: string | null;
  evidence_recorded_at: string | null;
}
