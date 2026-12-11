"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/bank-feed/use-bank-switch-campaign.ts (banking.web.09), for the Kopplingar
 * section (ConnectionsSettingsContent, tenancy.delta.06). It answers what the hook answers when the read of
 * GET /bank/open-payments/switch-progress failed: loaded, no progress, no deadline, so no surface shows anything
 * campaign-related. banking replaces it with the port. Row: docs/port/manifest/stubs/tenancy.csv.
 */

/** banking's open-payments-client.ts BankSwitchProgressView, as far as the Kopplingar rows read it. */
export interface BankSwitchProgressView {
  campaign: {
    on: boolean;
    deadline: string | null;
    days_left: number | null;
    passed: boolean;
  };
  /** Null when the campaign does not apply to the company. */
  company: { pending: Array<{ connection_id: string }> } | null;
}

export interface BankSwitchCampaignState {
  /** The read has answered (with an answer or a failure): what follows can act on `progress`. */
  loaded: boolean;
  /** Null until the read answered, or when it failed (the surfaces then show nothing campaign-related). */
  progress: BankSwitchProgressView | null;
  /** The deadline when the campaign is on and applies to the company (ISO date), else null. */
  deadline: string | null;
  /** Ask again (after a switch went through). */
  refresh: () => void;
}

const noop = () => {};

export function useBankSwitchCampaign(): BankSwitchCampaignState {
  markPortStub(
    "src/components/bank-feed/use-bank-switch-campaign.ts:useBankSwitchCampaign",
  );
  return { loaded: true, progress: null, deadline: null, refresh: noop };
}
