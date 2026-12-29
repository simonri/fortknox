"use client";

import { PortStub } from "@/lib/port-stub";
import type { SignerPageData } from "@/lib/signing/ceremony";

export interface SigningPageProps {
  /**
   * The door the page's calls go through: signerTokenBase(token) for the mailed link, memberSignerBase(signerId) for a
   * logged-in member who is the signer. Both answer the same shapes.
   */
  basePath: string;
  /** What GET {basePath} answers for this request (api.signing.ceremony.describe_for_signer). */
  initial: SignerPageData;
  /**
   * 'public': the standalone page behind the mailed link, under the sending company's own name and logo. 'member':
   * inside the dashboard panel, with the page title in the top bar.
   */
  variant: "public" | "member";
  /**
   * What comes after this signature, when the signing is one step of a longer errand (the board's årsredovisning: the
   * årsstämma, then Digital inlämning, where the fastställelseintyg is signed at Bolagsverket). Shown under the signed
   * state.
   */
  nextStep?: { body: string; href: string; label: string } | null;
}

/**
 * Stub of Accounted's src/components/signing/SigningPage.tsx (corporate.web.04), for its page (corporate.web.01): rendering throws. Row:
 * docs/port/manifest/stubs/corporate.csv.
 */
export function SigningPage(_props: SigningPageProps): never {
  throw new PortStub("src/components/signing/SigningPage.tsx:SigningPage");
}
