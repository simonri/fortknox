import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/settings/useSettings.ts useCompanySettings (tenancy.web.07), which
 * src/lib/reference-data/hooks.ts re-exports and the inbox booking dialogs read (BookDirectlyDialog,
 * BulkBookInboxDialog, integrations_core.web.03). CompanySettings (src/types) is typed by the fields those read.
 */
export type CompanySettings = {
  dimensions_enabled?: boolean | null;
  vat_registered?: boolean | null;
  /** TicWorkspace's profile lookup (integrations_core.web.05). */
  org_number?: string | null;
} & Record<string, unknown>;

export interface SettingsState {
  settings: CompanySettings | null;
  /** True while the fetch for the active company is in flight. */
  isLoading: boolean;
  /** True once a fetch finished without a row (or errored): distinct from loading. */
  error: boolean;
  updateSettings: (updates: Partial<CompanySettings>) => void;
  refetch: () => Promise<void>;
}

export function useCompanySettings(): SettingsState {
  throw new PortStub(
    "src/components/settings/useSettings.ts:useCompanySettings",
  );
}
