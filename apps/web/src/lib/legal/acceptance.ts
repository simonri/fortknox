// What the browser reads of Accounted's src/lib/legal/acceptance.ts; reading and recording are api.workspace.acceptance.

import {
  ACCEPTED_DOCUMENTS,
  LEGAL_DOCUMENTS,
  type LegalDocumentKey,
} from "./documents";

/** What the shells need to decide whether the prompt shows, as GET /dashboard/context answers it. */
export interface AcceptanceState {
  /** Documents not accepted at their current acceptanceVersion. Empty: nothing to ask. */
  pending: string[];
  /** user_preferences.analytics_consent: null when never asked. */
  analyticsConsent: boolean | null;
}

/** The current version of every document a person accepts, in the order the prompt lists them. */
export function currentAcceptanceVersions(): Array<{
  key: LegalDocumentKey;
  version: string;
}> {
  return ACCEPTED_DOCUMENTS.map((key) => ({
    key,
    version: LEGAL_DOCUMENTS[key].acceptanceVersion as string,
  }));
}
