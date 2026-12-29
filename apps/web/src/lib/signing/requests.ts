// The shapes of Accounted's src/lib/signing/requests.ts, with the src/lib/signing/types.ts unions they use, as the signing
// routes answer them; the requests themselves are the API's (api.signing.requests).

type SigningRequestStatus = "open" | "completed" | "declined" | "cancelled";
export type SigningRequestState = SigningRequestStatus | "expired";
type SignerStatus = "pending" | "signed" | "declined";
type SignerLockKind = "none" | "member" | "personnummer";
type SigningCreatedVia = "app" | "api" | "mcp";

export interface SignerView {
  signer_id: string;
  position: number;
  name: string;
  email: string | null;
  role_label: string | null;
  user_id: string | null;
  /** The årsredovisning slot this signer fills, on a request over a locked version. */
  annual_report_signature_id: string | null;
  lock: SignerLockKind;
  status: SignerStatus;
  signed_at: string | null;
  /** The name in the BankID the signer signed with. */
  bankid_name: string | null;
  declined_at: string | null;
  decline_reason: string | null;
  last_error_code: string | null;
  link_sent_at: string | null;
  last_reminded_at: string | null;
}

export interface SigningRequestView {
  signing_request_id: string;
  title: string;
  message: string | null;
  state: SigningRequestState;
  document_id: string;
  document_sha256: string;
  annual_report_version_id: string | null;
  created_by: string;
  created_via: SigningCreatedVia;
  created_at: string;
  expires_at: string;
  completed_at: string | null;
  declined_at: string | null;
  cancelled_at: string | null;
  signed_document_id: string | null;
  evidence_document_id: string | null;
  signers: SignerView[];
}

export interface CreatedSigner {
  signer_id: string;
  position: number;
  name: string;
  email: string | null;
  /** The årsredovisning slot this signer fills, on a request over a locked version. */
  annual_report_signature_id: string | null;
  lock: SignerLockKind;
  email_sent: boolean;
  /** The signer's link: answered only when no mail carried it. The URL is the credential. */
  url: string | null;
}

export interface CreatedSigningRequest {
  signing_request_id: string;
  status: "open";
  title: string;
  document_id: string;
  document_sha256: string;
  expires_at: string;
  signers: CreatedSigner[];
}

export type SigningRequestStatusFilter =
  | "open"
  | "completed"
  | "declined"
  | "cancelled";

export interface RemindedSigner {
  signing_request_id: string;
  signer_id: string;
  email_sent: boolean;
  /** The signer's new link when the mail did not go out (the old link stopped working). */
  url: string | null;
}
