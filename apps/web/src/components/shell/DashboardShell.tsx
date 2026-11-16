import type { ReactNode } from "react";
import { Suspense } from "react";
import AnalyticsIdentify from "@/components/AnalyticsIdentify";
import { AgentSheetProvider } from "@/components/agent/AgentSheetProvider";
import AgentTrigger from "@/components/agent/AgentTrigger";
import { BrowserSessionGuard } from "@/components/auth/BrowserSessionGuard";
import { SessionTimeoutController } from "@/components/auth/SessionTimeoutController";
import TrialExpiredDialog from "@/components/billing/TrialExpiredDialog";
import LazyCommandPalette from "@/components/common/LazyCommandPalette";
import CompanyTabSync from "@/components/dashboard/CompanyTabSync";
import DashboardNav from "@/components/dashboard/DashboardNav";
import { DashboardRouteShell } from "@/components/dashboard/DashboardRouteShell";
import HomeDomainSignpost from "@/components/dashboard/HomeDomainSignpost";
import { MainContainer } from "@/components/dashboard/MainContainer";
import { SandboxBanner } from "@/components/dashboard/SandboxBanner";
import { SystemNoticeBanner } from "@/components/dashboard/SystemNoticeBanner";
import { parseSystemNoticeUntil } from "@/components/dashboard/system-notice";
import OnboardingBackdrop from "@/components/onboarding/OnboardingBackdrop";
import { ReferenceDataSeed } from "@/components/providers/ReferenceDataSeed";
import { SettingsHotkey } from "@/components/settings/SettingsHotkey";
import { SupportDialogHost } from "@/components/support/SupportDialogHost";
import { CompanyProvider } from "@/contexts/CompanyContext";
import type {
  AccountingFramework,
  CompanyRole,
  EntityType,
} from "@/lib/analytics/properties";
import type { DashboardContext } from "@/lib/dashboard/context";

/**
 * The dashboard chrome Accounted's src/app/(dashboard)/layout.tsx rendered around every dashboard page, for one of
 * the three shells of GET /dashboard/context: the company dashboard, or the empty-state shell when there is no
 * active company (or a stale one). `showSignpost` replaces the page with the home-domain signpost.
 */
/**
 * Frame layout: on desktop the page is a rounded panel floating on the
 * warm-toned frame (bg-frame on the wrapper div), with its own inner
 * scroll. 10px margin against the frame; height is the remaining
 * viewport. The sidebar (fixed, --nav-w wide) sits borderless on the
 * frame, so the panel starts at ml-[var(--nav-w)]. On mobile the panel dissolves: full-width
 * document flow with the bottom nav, exactly as before.
 */
const MAIN_PANEL_CLASS =
  "safe-area-main-padding md:!pb-0 relative bg-background min-h-dvh " +
  "md:min-h-0 md:ml-[var(--nav-w)] md:mt-[10px] md:mr-[var(--agent-dock-w)] md:h-[calc(100vh-20px)] " +
  "md:overflow-y-auto md:rounded-xl md:border md:border-border " +
  "md:transition-[margin-left,margin-right] md:duration-300 md:ease-drawer";

/** The operator-set system notice: null when unset or expired, so the banner is not even rendered outside its window. */
function systemNoticeBanner(): ReactNode {
  const until = parseSystemNoticeUntil(
    import.meta.env.FORTKNOX_SYSTEM_NOTICE_UNTIL,
  );
  return until !== null ? <SystemNoticeBanner until={until} /> : null;
}

export function DashboardShell({
  context,
  showSignpost,
  children,
}: {
  context: DashboardContext;
  showSignpost: boolean;
  children: ReactNode;
}) {
  const notice = systemNoticeBanner();

  if (context.shell !== "company") {
    // No company (onboarding escape hatches and the byrå member's empty cockpit), or a stale active company pointing
    // at a deleted or inaccessible one: the empty-state dashboard, so the user can switch or create a company.
    return (
      <CompanyProvider value={context.companyContext}>
        <SessionTimeoutController />
        <BrowserSessionGuard />
        <AgentSheetProvider>
          <CompanyTabSync />
          <div className="min-h-dvh bg-frame md:flex md:flex-col">
            {notice}
            <DashboardNav
              companyName={context.appName.toLowerCase()}
              entityType="enskild_firma"
              isSandbox={false}
              extensionNavItems={context.extensionNavItems}
            />
            <main id="main-content" className={MAIN_PANEL_CLASS}>
              <MainContainer companyId={null}>{children}</MainContainer>
            </main>
            <SettingsHotkey />
            {context.shell === "no_company" && (
              <Suspense fallback={null}>
                <SupportDialogHost />
              </Suspense>
            )}
          </div>
        </AgentSheetProvider>
      </CompanyProvider>
    );
  }

  const { companyId, nav, signpost, analytics } = context;
  const isSandbox = context.companyContext.isSandbox;
  const body = showSignpost ? (
    <HomeDomainSignpost
      activeCompanyName={signpost.activeCompanyName}
      homedCompanies={signpost.homedCompanies}
      foreignCompanies={signpost.foreignCompanies}
    />
  ) : (
    children
  );

  return (
    <CompanyProvider value={context.companyContext}>
      <ReferenceDataSeed
        companyId={companyId}
        fiscalPeriods={context.seed.fiscalPeriods}
        cashAccounts={context.seed.cashAccounts}
        // undefined: not fetched, do not seed; null: no settings row yet, seed null (lib/reference-data/seed.ts).
        settings={context.settingsError ? undefined : context.settings}
      >
        <SessionTimeoutController />
        <BrowserSessionGuard />
        <DashboardRouteShell
          onboarding={
            <div className="relative min-h-dvh bg-background">
              <OnboardingBackdrop />
              <main id="main-content" className="relative z-10">
                {body}
              </main>
            </div>
          }
        >
          <AgentSheetProvider
            identity={context.agentIdentity}
            // Server-seeded panel geometry (docked width / floating rect / mode)
            // so the assistant opens at the user's persisted size without a jump.
            initialPanelPrefs={context.uiState.agent_panel}
          >
            <CompanyTabSync />
            <div
              id="dash-shell"
              className="min-h-dvh bg-frame md:flex md:flex-col"
            >
              {/* Skip to content link for keyboard/screen reader users */}
              <a
                data-ph-unmask
                href="#main-content"
                className="sr-only focus:not-sr-only focus:fixed focus:top-4 focus:left-4 focus:z-[100] focus:px-4 focus:py-2 focus:bg-primary focus:text-primary-foreground focus:rounded-lg focus:text-sm focus:font-medium"
              >
                Hoppa till innehåll
              </a>
              {isSandbox && <SandboxBanner />}
              {notice}
              <DashboardNav
                companyName={nav.companyName}
                entityType={nav.entityType}
                paysSalaries={nav.paysSalaries}
                dimensionsEnabled={nav.dimensionsEnabled}
                salesOrdersEnabled={nav.salesOrdersEnabled}
                quotesEnabled={nav.quotesEnabled}
                hasWebshop={nav.hasWebshop}
                hasMileage={nav.hasMileage}
                hasExpenseClaims={nav.hasExpenseClaims}
                arkivEnabled={nav.arkivEnabled}
                agentsEnabled={nav.agentsEnabled}
                isSandbox={isSandbox}
                extensionNavItems={context.extensionNavItems}
                userName={nav.userName}
                userEmail={nav.userEmail}
              />
              <main id="main-content" className={MAIN_PANEL_CLASS}>
                <MainContainer companyId={companyId}>{body}</MainContainer>
              </main>
              {/* One-time post-trial invitation. Sandbox/anonymous demo users have
                  no billing (their companies carry trial grants too), so the gate
                  lives here where both flags are known. Acknowledgement persists
                  per user AND company in user_preferences.ui_state, read with the
                  context so an acked dialog never flashes. */}
              {!isSandbox && !context.user.isAnonymous && (
                <TrialExpiredDialog
                  state={context.trialDialog.state}
                  companyId={companyId}
                  initialAcknowledged={context.trialDialog.initialAcknowledged}
                />
              )}
              <LazyCommandPalette />
              <SettingsHotkey />
            </div>
            {/* Outside #dash-shell on purpose: non-modal dialogs (booking,
                invoice) set `inert` on the shell while open, and the assistant
                entry point must stay clickable then, like the sheet itself. */}
            <AgentTrigger hidden={context.hideAssistantFab} />
            {!isSandbox && (
              <AnalyticsIdentify
                user={{
                  ...analytics.user,
                  email: analytics.user.email ?? undefined,
                  role: analytics.user.role as CompanyRole,
                }}
                identityHash={analytics.identityHash}
                company={{
                  ...analytics.company,
                  entityType: analytics.company.entityType as EntityType,
                  accountingFramework: analytics.company
                    .accountingFramework as AccountingFramework,
                }}
              />
            )}
          </AgentSheetProvider>
        </DashboardRouteShell>
      </ReferenceDataSeed>
    </CompanyProvider>
  );
}
