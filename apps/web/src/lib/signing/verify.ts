// VerifiedSigning of Accounted's src/lib/signing/verify.ts, the answer of POST /verifiera (api.signing.verify.verify_signed_file).

export interface VerifiedSigning {
  /** The file is the signed copy, or the original document that was signed. */
  match: "signed_copy" | "original";
  title: string;
  company_name: string;
  completed_at: string;
  signers: Array<{
    name: string;
    role_label: string | null;
    signed_at: string;
  }>;
}
