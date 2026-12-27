// The web half of Accounted's src/lib/bokslut/arsredovisning/signature-service.ts: the row the årsredovisning page
// lists. The API reads and writes it (api/annual_report/signature_service.py).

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
