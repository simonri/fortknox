// Port of Accounted's src/app/(dashboard)/hem-sections.tsx.

import { useSuspenseQuery } from "@tanstack/react-query";
import { type ReactNode, useMemo } from "react";
import { useTranslations } from "use-intl";
import { Link } from "@/components/auth/HrefLink";
import AttGoraSection from "@/components/dashboard/AttGoraSection";
import type { HemView } from "@/components/dashboard/att-gora-views";
import { HemNotices } from "@/components/dashboard/HemNotices";
import { dueStateOf } from "@/components/dashboard/need-model";
import ResumePane from "@/components/dashboard/ResumePane";
import NewUserChecklist, {
  type SieSweepOutcome,
  type SkippableSetupStep,
} from "@/components/onboarding/NewUserChecklist";
import type { GrantReview } from "@/lib/grants/types";
import { pageRead } from "@/lib/navigation/page-read";
import { expiringBankConnectionsFrom } from "@/lib/notices/predicates";
import type { Notice } from "@/lib/notices/types";
import type { AiClient, AiConnection } from "@/lib/onboarding/ai-clients";
import { vatDeadlineLine } from "@/lib/onboarding/checklist";
import type { ProviderName } from "@/lib/providers/types";
import type { OpenSuggestion } from "@/lib/suggestions/types";
import { formatDate } from "@/lib/utils";
import type { MissingUnderlagSample } from "@/lib/worklist/missing-underlag";
import type { ResumeItem } from "@/lib/worklist/resume";
import {
  type AttestedToPayDue,
  type BankSwitchDue,
  type DocumentToSignDue,
  type ExpensePayoutDue,
  type PaymentFailedDue,
  type PaymentsToSignDue,
  type PaymentsVerificationDue,
  type SkattekontoPaymentDue,
  type SuggestedMatch,
  type SupplierInvoiceAttestDue,
  type SupplierPayeeChangeDue,
  WORKLIST_CATEGORIES,
  type WorklistCounts,
} from "@/lib/worklist/types";
import type {
  InitialSetupState,
  MomsPeriod,
  OnboardingProgress,
} from "@/types";

/**
 * Hem's streamed sections. Each reads its own data and is rendered behind
 * its own <Suspense> in the route, so the greeting shell paints as soon as
 * the page's small first read resolves and each block fills in when its own
 * read lands. Fortknox: the queries are the API's (api.workspace.hem), one
 * GET per section.
 */

export function HemNoticesSection({ companyId }: { companyId: string | null }) {
  // Degraded-state notices (lib/notices): broken/expiring bank connections,
  // failing backups, the wrong-account hint (#1231), priority-ordered and
  // dismissal-filtered, less those with a place of their own on Hem.
  const { data: notices } = useSuspenseQuery(
    pageRead<Notice[]>("/hem/notices", companyId),
  );
  return <HemNotices notices={notices} />;
}

/** GET /hem/checklist's data. */
export interface HemChecklistAnswer extends OnboardingProgress {
  nextVatDueDate: string | null;
  skippedSteps: SkippableSetupStep[];
  skvOmbudEnabled: boolean;
  skvOmbudWaiting: boolean;
  unfinishedConnect: { provider: ProviderName } | null;
  sieSweep: SieSweepOutcome | null;
}

export function HemChecklistSection({
  companyId,
  initialSetup,
  hasMcpKey,
  vatRegistered,
  momsPeriod,
}: {
  companyId: string | null;
  initialSetup: InitialSetupState;
  /** An agent is connected: AiConnection.connected (lib/onboarding/ai-clients). */
  hasMcpKey: boolean;
  vatRegistered: boolean;
  momsPeriod: MomsPeriod | null;
}) {
  const { data } = useSuspenseQuery(
    pageRead<HemChecklistAnswer>("/hem/checklist", companyId),
  );
  return (
    <NewUserChecklist
      initialState={initialSetup}
      hasBookkeepingImported={data.hasSIEImport}
      hasBankConnected={data.hasBankConnected}
      hasSkatteverketConnected={data.hasSkatteverketConnected}
      skvOmbudEnabled={data.skvOmbudEnabled}
      skvOmbudWaiting={data.skvOmbudWaiting}
      hasInboxItems={data.hasInboxItems}
      hasMcpKey={hasMcpKey}
      skippedSteps={data.skippedSteps}
      vatLine={vatDeadlineLine({
        vatRegistered,
        momsPeriod,
        nextVatDueDate: data.nextVatDueDate,
      })}
      unfinishedConnect={data.unfinishedConnect}
      sieSweep={data.sieSweep}
    />
  );
}

/** GET /hem/panes' data. */
export interface HemPanesAnswer {
  todayIso: string;
  /** null: the counts could not be read (their owner is not ported yet). */
  worklist: WorklistCounts | null;
  expensePayouts: ExpensePayoutDue[];
  attestsDue: SupplierInvoiceAttestDue[];
  documentsToSign: DocumentToSignDue[];
  skattekontoPayment: SkattekontoPaymentDue | null;
  attestedToPay: AttestedToPayDue | null;
  paymentsToSign: PaymentsToSignDue | null;
  missingUnderlag: MissingUnderlagSample;
  bankSwitches: BankSwitchDue[];
  paymentsVerification: PaymentsVerificationDue | null;
  supplierPayeeChanges: SupplierPayeeChangeDue[];
  paymentsFailed: PaymentFailedDue[];
  invoiceSets: SuggestedMatch[];
  suggestions: OpenSuggestion[];
  openQuestions: number;
  grantReview: GrantReview | null;
  resumeItems: ResumeItem[];
  bankConnections: {
    id: string;
    bank_name: string | null;
    consent_expires: string | null;
  }[];
  emptyLedger: boolean;
  noBankFeed: boolean;
  hasActiveBankConnection: boolean;
  skvOmbudEnabled: boolean;
  skvOmbudWaiting: boolean;
  nextDeadline: { title: string; due_date: string } | null;
}

/** Counts nobody could read: zeros that say so, never "Allt är klart". */
const UNREAD_WORKLIST: WorklistCounts = {
  counts: Object.fromEntries(
    WORKLIST_CATEGORIES.map((category) => [category, 0]),
  ) as WorklistCounts["counts"],
  total: 0,
  incomplete: true,
};

export function HemPanesSection({
  companyId,
  setupOpen,
  hasSkatteverketConnected,
  aiConnection,
  firstTaskClient,
  view = "hem",
  initialStep = null,
  afterHeadline,
}: {
  /** Which face of Att göra to draw (AttGoraSection.view). */
  view?: HemView;
  /** Börja: the step to open on. */
  initialStep?: string | null;
  /** Hem: Kom igång, drawn under the headline. */
  afterHeadline?: ReactNode;
  companyId: string | null;
  setupOpen: boolean;
  hasSkatteverketConnected: boolean;
  /** See AttGoraSection.aiConnection. */
  aiConnection: AiConnection;
  /** See AttGoraSection.firstTaskClient. */
  firstTaskClient: AiClient | null;
}) {
  const { data } = useSuspenseQuery(
    pageRead<HemPanesAnswer>(
      `/hem/panes?view=${view}&setup_open=${setupOpen}&skatteverket_connected=${hasSkatteverketConnected}`,
      companyId,
    ),
  );
  // Same day-math as the bank_connection_expiring notice predicate
  // (lib/notices/predicates.ts): the Bevaka row and the notice can never
  // disagree on the threshold.
  const expiringBankConnections = useMemo(
    () => expiringBankConnectionsFrom(data.bankConnections),
    [data.bankConnections],
  );

  return (
    <AttGoraSection
      view={view}
      initialStep={initialStep}
      todayIso={data.todayIso}
      afterHeadline={afterHeadline}
      facts={
        data.nextDeadline ? (
          <NextDeadline deadline={data.nextDeadline} todayIso={data.todayIso} />
        ) : null
      }
      resume={view === "borja" ? null : <ResumePane items={data.resumeItems} />}
      worklist={data.worklist ?? UNREAD_WORKLIST}
      expensePayouts={data.expensePayouts}
      attestsDue={data.attestsDue}
      documentsToSign={data.documentsToSign}
      skattekontoPayment={data.skattekontoPayment}
      attestedToPay={data.attestedToPay}
      paymentsToSign={data.paymentsToSign}
      missingUnderlag={data.missingUnderlag}
      bankSwitches={data.bankSwitches}
      paymentsVerification={data.paymentsVerification}
      supplierPayeeChanges={data.supplierPayeeChanges}
      paymentsFailed={data.paymentsFailed}
      invoiceSets={data.invoiceSets}
      suggestions={data.suggestions}
      openQuestions={data.openQuestions}
      grantReview={data.grantReview}
      expiringBankConnections={expiringBankConnections}
      emptyLedger={data.emptyLedger}
      noBankFeed={data.noBankFeed}
      hasActiveBankConnection={data.hasActiveBankConnection}
      hasSkatteverketConnection={hasSkatteverketConnected}
      skvOmbudEnabled={data.skvOmbudEnabled}
      skvOmbudWaiting={data.skvOmbudWaiting}
      aiConnection={aiConnection}
      firstTaskClient={firstTaskClient}
      // While the getting-started checklist is open it carries the bank
      // and Skatteverket steps itself; afterwards the kopplingar row keeps
      // the connections visible for whoever declined them in the books act.
      showKopplingar={!setupOpen}
    />
  );
}

/** Hem's glance line: the next open deadline, its stored title as /deadlines shows it. */
function NextDeadline({
  deadline,
  todayIso,
}: {
  deadline: { title: string; due_date: string };
  todayIso: string;
}) {
  const tHem = useTranslations("hem");
  // Due today or tomorrow is said in words (the row's own state); any other day is its date.
  const state = dueStateOf(deadline.due_date, todayIso);
  return (
    <p className="mt-1.5 text-[13px] text-muted-foreground">
      {/* The label never breaks in two; on a narrow screen the deadline wraps under it as one piece. */}
      <Link
        href="/deadlines"
        className="group inline-flex min-h-7 flex-wrap items-baseline gap-x-1.5 py-1"
      >
        <span className="whitespace-nowrap">{tHem("next_deadline")}</span>
        <span className="font-medium text-strong group-hover:underline group-hover:underline-offset-[3px]">
          {state === "today" ? (
            tHem("next_deadline_today")
          ) : state === "tomorrow" ? (
            tHem("next_deadline_tomorrow")
          ) : (
            <span className="date-figures">
              {formatDate(deadline.due_date)}
            </span>
          )}
          , {deadline.title}
        </span>
      </Link>
    </p>
  );
}
