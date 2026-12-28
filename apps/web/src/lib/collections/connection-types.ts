/**
 * What the collections settings routes answer: the types of Accounted's src/lib/collections/availability.ts,
 * connection.ts and connection-service.ts (invoicing.web.08). Those services run in the API.
 */
import type { PayoutOption } from "@/lib/collections/activation-form";
import type {
  CollectionsConnectionState,
  CollectionsConnectionSubStatus,
  CollectionsFeatures,
} from "@/lib/collections/connect-contract";
import type { CollectionsStartState } from "@/lib/collections/flags";
import type { EntityType } from "@/types";

/** lib/collections/port.ts CollectionsRoute. */
export type CollectionsRoute = "connect" | "fake";
export type ConnectionHealth = "ok" | "degraded" | "action_required";
export type LadderMode = "off" | "staged";
export type StartStep = "reminder" | "collection";

/** What a person is asked to do about a connection in trouble. */
export type HealthAction = "retry_later" | "contact_support";

export interface ProviderTerms {
  version: string;
  url: string | null;
  accepted: boolean;
}

export interface CollectionConnectionView {
  id: string;
  route: CollectionsRoute;
  displayName: string;
  state: CollectionsConnectionState;
  subStatus: CollectionsConnectionSubStatus | null;
  health: ConnectionHealth | null;
  healthCause: string | null;
  healthAction: HealthAction | null;
  providerTerms: ProviderTerms | null;
  catalogueTermsVersion: string;
  termsVersion: string | null;
  consentedAt: string;
  submittedAt: string | null;
  activatedAt: string | null;
  /** Onboarding reached the provider: there is a handle to act on. */
  onboarded: boolean;
  settings: {
    minimumAmount: number;
    defaultStartStep: StartStep;
    reminderFeeTermsSince: string | null;
    lateInterestPercent: number | null;
    lateInterestAgreedSince: string | null;
    distributionEnabled: boolean;
    ladderMode: LadderMode | null;
    ladderDaysAfterDue: number;
    clearingAccount: string;
    payoutAccount: string;
    autoBookCollectedPayments: boolean;
    autoBookSettlements: boolean;
  };
}

/**
 * GET /api/collections/availability: everything the UI needs to decide what
 * to render for collections and delivery, in one read. The UI decides from
 * this alone (build spec 1.8, 3.1).
 */
export interface CollectionsAvailability {
  /** COLLECTIONS_ENABLED on this installation. */
  enabled: boolean;
  /** This company is in COLLECTIONS_PILOT_COMPANIES. */
  pilot: boolean;
  /** The company holds the paid capability `collections`. */
  capability: boolean;
  /** An open case, an unbooked collected payment or an unbooked settlement exists. */
  obligations: boolean;
  /** A sandbox company: the fake provider, a "test mode" banner, nothing reaches a customer. */
  sandbox: boolean;
  /** Where the start entry points stand (flags.ts collectionsStartState). */
  start: CollectionsStartState;
  /** COLLECTIONS_LADDER_ENABLED and COLLECTIONS_DELIVERY_ENABLED. */
  ladderEnabled: boolean;
  deliveryEnabled: boolean;
  connection: {
    state: CollectionsConnectionState;
    subStatus: CollectionsConnectionSubStatus | null;
    health: ConnectionHealth | null;
    distributionEnabled: boolean;
    ladderMode: LadderMode | null;
    displayName: string;
  } | null;
  /** From the catalogue; null when it is unreachable, or not read because nothing would show it. */
  provider: {
    displayName: string;
    termsUrl: string | null;
    feeSummarySv: string | null;
    portalUrl: string | null;
    features: CollectionsFeatures;
  } | null;
  /**
   * The provider's name to show: the catalogue's, else the one stored on the
   * connection row, else null (the UI then says "inkassobolaget").
   */
  displayName: string | null;
  /**
   * The provider's square mark (provider-mark.ts): null on the fake route, in
   * a sandbox and without a connector, where the UI shows the initials chip.
   */
  markUrl: string | null;
}

export interface ActivationCompany {
  name: string;
  orgNumber: string | null;
  entityType: EntityType;
  /**
   * Enskild firma: applies as a business (sole_trader) under its org number,
   * which is the owner's personnummer; nothing else about the owner is asked.
   */
  soleTrader: boolean;
  addressLine1: string | null;
  addressLine2: string | null;
  postalCode: string | null;
  city: string | null;
  email: string | null;
  phone: string | null;
  vatRegistered: boolean;
  vatNumber: string | null;
}

export interface ActivationContext {
  company: ActivationCompany;
  payoutOptions: PayoutOption[];
  /** The bank account customer invoices in SEK pay to, preselected. */
  defaultPayoutCashAccountId: string | null;
}
