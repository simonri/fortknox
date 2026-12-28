import { useLocation } from "@tanstack/react-router";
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
import { LegalAcceptanceGate } from "@/components/legal/LegalAcceptanceGate";
import OnboardingBackdrop from "@/components/onboarding/OnboardingBackdrop";
import { FiscalScopeProvider } from "@/components/providers/FiscalScopeProvider";
import { ReferenceDataSeed } from "@/components/providers/ReferenceDataSeed";
import { SettingsHotkey } from "@/components/settings/SettingsHotkey";
import { SupportDialogHost } from "@/components/support/SupportDialogHost";
import { SupportDock } from "@/components/support/SupportDock";
import { CompanyProvider } from "@/contexts/CompanyContext";
import type {
  AccountingFramework,
  CompanyRole,
  EntityType,
} from "@/lib/analytics/properties";
import { useBranding } from "@/lib/branding/brand-context";
import type { DashboardContext } from "@/lib/dashboard/context";
import {
  dashboardTabTitle,
  useDashboardTabTitle,
} from "@/lib/dashboard/tab-title";
import type { CompanySettings } from "@/types";

/**
 * The dashboard chrome Accounted's src/app/(dashboard)/layout.tsx rendered around every dashboard page, for one of
 * the three shells of GET /dashboard/context: the company dashboard, or the empty-state shell when there is no
 * active company (or a stale one). `showSignpost` replaces the page with the home-domain signpost.
 *
 * Accounted wrapped every branch in AllMessagesProvider because its root layout handed client components only the
 * public and auth namespaces; the SPA's root route provides the whole catalog, so the shells need no provider of
 * their own (DECISIONS 2026-12-02 web_shell.delta.01).
 */

/**
 * Frame layout: on desktop the window is the warm frame (bg-frame), a column
 * of the banners (sandbox, system notice) and under them the shell
 * (DashboardNav): the icon rail on the frame and ONE rounded panel, 10px
 * from the frame's edges, that holds the area sidebar and the page. The
 * frame is exactly the window (h-dvh), so a banner takes its height from the
 * panel instead of pushing it out of view. The page (<main>) is the panel's
 * right column and its own scroll container. On mobile the panel dissolves:
 * full-width document flow with the bottom nav. The frame pads by the side
 * safe-area insets (safe-area-x-padding), so a phone held sideways keeps the
 * rail and the page clear of its notch; the insets are 0 everywhere else.
 */
export const SHELL_FRAME_CLASS =
  "safe-area-x-padding min-h-dvh bg-frame md:flex md:h-dvh md:flex-col md:overflow-hidden";
export const MAIN_PANEL_CLASS =
  "safe-area-main-padding md:!pb-0 relative bg-background min-h-dvh " +
  "md:min-h-0 md:min-w-0 md:flex-1 md:overflow-y-auto";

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
  const { pathname } = useLocation();
  const notice = systemNoticeBanner();
  // The person's favourite menu rows (ui_state.nav_favorites), handed to the
  // sidebar of every shell below so the Favoriter group is there on first
  // paint. Per person, so it is read before any company is.
  const navFavorites = context.uiState.nav_favorites;
  // generateMetadata: the tab names the active company, `<company_name> · <appName>` with the host brand's name.
  const { appName } = useBranding();
  useDashboardTabTitle(
    dashboardTabTitle(
      context.shell === "company" ? context.settings : null,
      appName,
    ),
  );

  if (context.shell !== "company") {
    // No company (onboarding escape hatches and the byrå member's empty cockpit), or a stale active company pointing
    // at a deleted or inaccessible one: the empty-state dashboard, so the user can switch or create a company.
    return (
      <CompanyProvider value={context.companyContext}>
        <SessionTimeoutController />
        <BrowserSessionGuard />
        <FiscalScopeProvider>
          <AgentSheetProvider>
            <CompanyTabSync />
            <div className={SHELL_FRAME_CLASS}>
              {notice}
              <DashboardNav
                navGate={context.navGate}
                extensionNavItems={context.extensionNavItems}
                navFavorites={navFavorites}
              >
                <main id="main-content" className={MAIN_PANEL_CLASS}>
                  <MainContainer companyId={null}>{children}</MainContainer>
                </main>
              </DashboardNav>
              <SettingsHotkey />
              <Suspense fallback={null}>
                <SupportDialogHost />
              </Suspense>
              {/* biome-ignore lint/a11y/useValidAriaRole: the company role LegalAcceptanceGate takes, not an ARIA role. */}
              <LegalAcceptanceGate
                state={context.acceptance}
                pathname={pathname}
                company={null}
                role={null}
                isAnonymous={context.user.isAnonymous}
              />
            </div>
          </AgentSheetProvider>
        </FiscalScopeProvider>
      </CompanyProvider>
    );
  }

  const { companyId, nav, navGate, signpost, analytics } = context;
  const companyContext = context.companyContext;
  const isSandbox = companyContext.isSandbox;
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
    <CompanyProvider value={companyContext}>
      <ReferenceDataSeed
        companyId={companyId}
        // A read that failed is not seeded: an empty list would stand as the
        // answer ("no fiscal years") for every consumer until a reload, where
        // an unseeded key is read by the browser as before.
        fiscalPeriods={context.seed.fiscalPeriods ?? undefined}
        cashAccounts={context.seed.cashAccounts ?? undefined}
        // undefined: not fetched, do not seed; null: no settings row yet, seed null (lib/reference-data/seed.ts).
        settings={
          context.settingsError
            ? undefined
            : (context.settings as CompanySettings | null)
        }
      >
        <SessionTimeoutController />
        <BrowserSessionGuard />
        <FiscalScopeProvider>
          <DashboardRouteShell
            onboarding={
              <div className="relative min-h-dvh bg-background">
                {/* The books act writes into the active company like any page: it
                    runs inside the same company guard as the shell below. First in
                    the branch, so its fetch guard is installed before the act's
                    own first request. */}
                <CompanyTabSync />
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
              <div id="dash-shell" className={SHELL_FRAME_CLASS}>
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
                  navGate={navGate}
                  isSandbox={isSandbox}
                  extensionNavItems={context.extensionNavItems}
                  userName={nav.userName}
                  userEmail={nav.userEmail}
                  showDiscordInvite={context.showDiscordInvite}
                  navFavorites={navFavorites}
                >
                  <main id="main-content" className={MAIN_PANEL_CLASS}>
                    <MainContainer companyId={companyId}>{body}</MainContainer>
                  </main>
                </DashboardNav>
                {/* One-time post-trial invitation. Sandbox/anonymous demo users have
                    no billing (their companies carry trial grants too), so the gate
                    lives here where both flags are known. Acknowledgement persists
                    per user AND company in user_preferences.ui_state, read with the
                    context so an acked dialog never flashes. */}
                {!isSandbox && !context.user.isAnonymous && (
                  <TrialExpiredDialog
                    state={context.trialDialog.state}
                    companyId={companyId}
                    initialAcknowledged={
                      context.trialDialog.initialAcknowledged
                    }
                  />
                )}
                {/* The palette lists the shell's own rows, gated as the sidebar gates them. */}
                <LazyCommandPalette navGate={navGate} />
                <SettingsHotkey />
                {/* ?support=1, the link in the "we have answered" mail. Every shell
                    mounts it: this one lacked it, so the link opened nothing for
                    anyone with a company (crm#1393). */}
                <Suspense fallback={null}>
                  <SupportDialogHost />
                </Suspense>
                <LegalAcceptanceGate
                  state={context.acceptance}
                  pathname={pathname}
                  company={{ id: companyId, name: signpost.activeCompanyName }}
                  role={companyContext.role}
                  isSandbox={isSandbox}
                  isAnonymous={context.user.isAnonymous}
                />
              </div>
              {/* Outside #dash-shell on purpose: non-modal dialogs (booking,
                  invoice) set `inert` on the shell while open, and the assistant
                  entry point must stay clickable then, like the sheet itself.
                  Where the company has no chat, the corner is the support's: the
                  panel every door to the AI assistant opens, and its floating
                  button. */}
              {companyContext.assistantChatEnabled !== false ? (
                <AgentTrigger hidden={context.hideAssistantFab} />
              ) : companyContext.supportAssistant ? (
                <SupportDock
                  pillHidden={context.uiState.support_fab_hidden === true}
                />
              ) : null}
              {!isSandbox && (
                <AnalyticsIdentify
                  user={{
                    ...analytics.user,
                    email: analytics.user.email ?? undefined,
                    role: analytics.user.role as CompanyRole,
                  }}
                  identityHash={analytics.identityHash}
                  analyticsConsent={
                    context.acceptance.analyticsConsent !== false
                  }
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
        </FiscalScopeProvider>
      </ReferenceDataSeed>
    </CompanyProvider>
  );
}
