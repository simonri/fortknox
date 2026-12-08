import type { CapabilityKey } from "@/lib/entitlements/keys";
import type { ModuleId } from "@/lib/modules/manifest";
import type { EntityType } from "@/types";

// Stub of Accounted's src/components/dashboard/nav-v2.ts (reports.web.02): its two types, copied verbatim, because
// lib/navigation/nav-gates.ts and the command palette (web_shell.delta.01) read them before reports ports the menu
// tree (NAV_V2_TOP, NAV_V2_COMPANY).

/**
 * Visibility gates shared by the v1 nav items and the v2 tree. DashboardNav
 * evaluates them once (passesGates) so a surface hides for exactly the same
 * reason in both shells.
 */
export interface NavGateFlags {
  href: string;
  /**
   * The module (lib/modules/manifest.ts) the surface belongs to. The menu
   * hides it when the resolved capabilities (lib/modules/capabilities.ts)
   * say the module's package is switched off or not in the company's
   * country, or the module is not offered for the legal form (payroll for
   * an enskild firma that does not pay salaries, #782). Required: a menu
   * item without a module is a feature no package can switch
   * (__tests__/nav-modules.test.ts).
   */
  module: ModuleId;
  requiresDimensions?: boolean;
  requiresSalesOrders?: boolean;
  // Offerter: company_settings.quotes_enabled (UI-visibility gate only; the
  // /quotes page and the APIs work regardless, existing quotes are kept).
  requiresQuotes?: boolean;
  requiresWebshop?: boolean;
  /** Kassarapporter: a POS connection exists, live or ended (computed by the layout). */
  requiresPosSales?: boolean;
  requiresMileage?: boolean;
  requiresExpenses?: boolean;
  // Arkiv: shown only for companies in the ARKIV_COMPANY_IDS rollout (computed by the layout).
  requiresArkiv?: boolean;
  /** Signeringar: shown only where BankID document signing is switched on (lib/navigation/nav-rollouts.ts). */
  requiresSigning?: boolean;
  /**
   * The one Bolaget row: shown where Avtal och åtaganden is open, or the
   * registers are (the rollout and a form that keeps an aktiebok).
   */
  requiresBolagetHub?: boolean;
  /** A Bolaget register page (aktiebok, styrelse): the rollout and a form that keeps an aktiebok (lib/bolaget/hub.ts `registers`). */
  requiresBolagetRegisters?: boolean;
  /** A Bolaget page for meetings, capital or owner tax: the rollout alone (lib/bolaget/hub.ts `money`). */
  requiresBolagetMoney?: boolean;
  /** Avtal och åtaganden (/bolaget/avtal): the commitments rollout, any form (lib/bolaget/hub.ts `agreements`). */
  requiresCommitments?: boolean;
  /** A page of the MCP server extension (/settings/api): shown only where that extension is built in. */
  requiresMcpExtension?: boolean;
  /** The Agenter page (/skills); hidden in production while it is finished (lib/agent-skills/flag.ts). */
  requiresAgents?: boolean;
  /** What the Agenter page replaces (the Arbetssätt view of the wiki): hidden where that page is open. */
  hiddenWithAgents?: boolean;
  /** Shown only where the agent picture is switched on for the company (AGENT_PICTURE_COMPANY_IDS, lib/env/agent-picture-switch.ts). */
  requiresAgentPicture?: boolean;
  /** Hidden where the agent picture is switched on: the picture holds what the row opens, or shows it from its own rows. */
  hiddenWithAgentPicture?: boolean;
  /** The built-in chat (/chat): hidden where it is switched off (ASSISTANT_CHAT_ENABLED, lib/env/assistant-chat-switch.ts). */
  requiresAssistantChat?: boolean;
  /** Fakta in the wiki: only where Arkiv reads the company's documents (lib/arkiv/flag.ts isArkivBrainEnabled). */
  requiresArkivBrain?: boolean;
  /** The new Inkorg page (/inkorg): shown only for companies in the INKORG_V2_COMPANY_IDS rollout (lib/inkorg/flag.ts). */
  requiresInkorgV2?: boolean;
  /** Att bokföra (/att-bokfora): shown only for companies in the BOOKING_SCREEN_COMPANY_IDS rollout (lib/env/booking-screen-switch.ts). */
  requiresBookingScreen?: boolean;
  /** What the new Inkorg page replaces (Underlag under Inköp): hidden for the companies in that rollout. */
  hiddenWithInkorgV2?: boolean;
  /** The Autogiro page (/invoices/autogiro): shown only for companies in the AUTOGIRO_COMPANY_IDS rollout (lib/invoices/autogiro/flag.ts). */
  requiresAutogiro?: boolean;
  /** The question list (/questions): shown only for companies in the COMPANY_QUESTIONS_COMPANY_IDS rollout (lib/env/company-questions-switch.ts). */
  requiresCompanyQuestions?: boolean;
  requiredCapability?: CapabilityKey;
  /** Show only for these legal forms (one or several). */
  entityOnly?: EntityType | readonly EntityType[];
  byraOnly?: boolean;
  hidden?: boolean;
  comingSoon?: boolean;
  betaBadge?: boolean;
  newBadge?: boolean;
}

/**
 * Sidebar tree (UI v2 PR 2, the default since PR #2390). Sections are the
 * prototype's BOLAGET list; a section's sub-items render under it while the
 * section is active, so nothing the old rail reached became a dead end.
 * Every href here already has a page; PR 3 to PR 8 change what the pages
 * show, not where they live. Settings, help and the company switcher live
 * in the user menu at the bottom, so the sidebar has no bottom group.
 */
export interface NavV2Item extends NavGateFlags {
  labelKey: string;
  sub?: NavV2Item[];
}

// The menu tree, empty until reports ports it (reconciliation-redirect.test.ts, web_shell.delta.03, reads both).
export const NAV_V2_TOP: NavV2Item[] = [];
export const NAV_V2_COMPANY: NavV2Item[] = [];
