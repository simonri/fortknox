// SignerPageData of Accounted's src/lib/signing/ceremony.ts, the answer of GET /signera/{token} and /signing/me/{signer_id}
// (api.signing.ceremony.describe_for_signer); the ceremony itself runs on the API.

import type { SignerView, SigningRequestState } from "@/lib/signing/requests";

export interface SignerPageData {
  request: {
    title: string;
    message: string | null;
    company_name: string;
    /** The company's own logo (signingSenderBrand), or null: the page draws its initials. */
    logo_url: string | null;
    /** The platform the request went out through, for "via Fortknox": the brand's app name under a white label. */
    platform_name: string;
    requester: string;
    /** When the request went out. */
    sent_at: string;
    file_name: string;
    sha256: string;
    state: SigningRequestState;
    expires_at: string;
    /** Everyone has signed and the signed copy is sealed: the page offers it for download. */
    signed_copy: boolean;
  };
  signer: {
    /** The signer's place in `signers`, so the page can mark their own row. */
    position: number;
    name: string;
    role_label: string | null;
    status: SignerView["status"];
    signed_at: string | null;
    bankid_name: string | null;
    /** Locked to one person's BankID (the page says so). */
    locked: boolean;
    last_error_code: string | null;
  };
  /** Everyone asked to sign, without their addresses, and when each signed. */
  signers: Array<{
    position: number;
    name: string;
    role_label: string | null;
    status: SignerView["status"];
    signed_at: string | null;
  }>;
}

/** What POST {door}/start answers (api.signing.ceremony.start_signature). */
export interface StartedSigning {
  auto_start_token: string;
  qr_start_token: string;
  qr_start_secret: string;
  expires_at: string;
}

/** What POST {door}/poll answers (api.signing.ceremony.poll_signature). */
export type SignerPollAnswer =
  | { state: "idle" }
  | {
      state: "pending";
      hint_code: string | null;
      qr_start_token: string | null;
      qr_start_secret: string | null;
    }
  | { state: "failed"; hint_code: string | null; code: string | null }
  | { state: "signed"; signed_at: string | null; completed: boolean };
