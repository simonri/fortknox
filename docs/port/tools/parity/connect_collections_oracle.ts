/**
 * Oracle for the collections family of packages/connect-contract (owner values in api/mcp/connect_collections_contract.py,
 * invoicing.api.15) and lib/collections' activation form and fake adapter. Recorded by record_invoicing_collections.py.
 */

import {
  COLLECTIONS_MAX_DOCUMENT_CHARS,
  COLLECTIONS_OPERATIONS,
  COLLECTIONS_START_ACTIONS,
  COLLECTIONS_START_OPERATIONS,
  type CollectionsOperation,
} from "@accounted/connect-contract";
import { COLLECTIONS_FIXTURES } from "@/../packages/connect-contract/src/__tests__/fixtures";
import {
  SAMPLE_MULTI_CLAIM_SETTLEMENT,
  SAMPLE_SETTLEMENTS,
} from "@/lib/collections/__tests__/settlement-samples";
import * as form from "@/lib/collections/activation-form";
import {
  createFakeCollectionsAdapter,
  createFakeCollectionsStore,
  FAKE_COLLECTIONS_FEATURES,
  FAKE_DELIVERY_FEATURES,
  FAKE_PROVIDER_PROFILE,
} from "@/lib/collections/adapters/fake";

interface Parsed {
  success: boolean;
  data?: unknown;
  error?: { issues: { code: string; path: PropertyKey[]; message: string }[] };
}

const parsed = (r: Parsed) =>
  r.success
    ? { success: true, data: r.data }
    : {
        success: false,
        issues: r.error?.issues.map(({ code, path, message }) => ({
          code,
          path,
          message,
        })),
      };

export const table = () => ({
  operations: Object.fromEntries(
    Object.entries(COLLECTIONS_OPERATIONS).map(
      ([name, { method, path, company }]) => [name, { method, path, company }],
    ),
  ),
  startActions: COLLECTIONS_START_ACTIONS,
  startOperations: COLLECTIONS_START_OPERATIONS,
  maxDocumentChars: COLLECTIONS_MAX_DOCUMENT_CHARS,
  fakeProfile: FAKE_PROVIDER_PROFILE,
  fakeFeatures: FAKE_COLLECTIONS_FEATURES,
  fakeDeliveryFeatures: FAKE_DELIVERY_FEATURES,
});

export const fixtures = () => COLLECTIONS_FIXTURES;

/** The provider's test payouts of 2026-10-14 (settlement-samples.ts), for the settlement cases of invoicing.api.19. */
export const settlementSamples = () => ({
  settlements: SAMPLE_SETTLEMENTS,
  multiClaim: SAMPLE_MULTI_CLAIM_SETTLEMENT,
});

export const parse = (
  operation: CollectionsOperation,
  side: "request" | "response",
  body: unknown,
) => parsed(COLLECTIONS_OPERATIONS[operation][side].safeParse(body) as Parsed);

const SCHEMAS = {
  consent: form.ConsentBodySchema,
  onboarding: form.OnboardingBodySchema,
  terms: form.TermsBodySchema,
  signature: form.SignatureBodySchema,
  settings: form.SettingsPatchSchema,
};

export const parseForm = (schema: keyof typeof SCHEMAS, body: unknown) =>
  parsed(SCHEMAS[schema].safeParse(body) as Parsed);

export const validateCompanyStep = form.validateCompanyStep;
export const validateKycStep = form.validateKycStep;
export const validateRulesStep = form.validateRulesStep;
export const validateBookingAccounts = form.validateBookingAccounts;
export const payoutOptions = form.payoutOptions;

/** One case walked through `steps` ([minutes after opening, operation, input without caseRef]); every answer in order. */
export const walk = async (
  open: Record<string, unknown>,
  steps: [
    number,
    (
      | "getCase"
      | "caseAction"
      | "registerPayment"
      | "revertPayment"
      | "registerCreditNote"
    ),
    Record<string, unknown>,
  ][],
) => {
  const openedAt = Date.parse("2026-10-04T08:00:00Z");
  let now = openedAt;
  const adapter = createFakeCollectionsAdapter({
    now: () => new Date(now),
    store: createFakeCollectionsStore(),
  });
  const ctx = {
    companyId: "company-1",
    connectionHandle: "fake-connection-company-1",
  };
  const receipt = await adapter.openCase(ctx, open as never);
  const caseRef = receipt.case.caseRef;
  const answers: unknown[] = [receipt];
  for (const [minutes, operation, input] of steps) {
    now = openedAt + minutes * 60_000;
    try {
      answers.push(
        await adapter[operation](ctx, { ...input, caseRef } as never),
      );
    } catch (error) {
      const { code, message, detail } = error as Error & {
        code: string;
        detail: string | null;
      };
      answers.push({ refused: code, message, detail });
    }
    answers.push(await adapter.getCase(ctx, { caseRef }));
  }
  return answers;
};
