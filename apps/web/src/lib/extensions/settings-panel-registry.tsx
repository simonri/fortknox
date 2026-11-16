import type { ComponentType } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/extensions/settings-panel-registry.tsx (integrations_core.web.05), for
 * BankingSettingsContent (tenancy.web.06). Accounted mapped six extension ids to their dynamically imported settings
 * panels; each panel is its integration's own component, ported with that module. Until then every registered id maps
 * to a placeholder that renders nothing, so a page keeps Accounted's "panel registered" branch (and does not fall back
 * to its "not enabled" state) while the panel itself is missing. Unregistered ids return null, as before. Rows:
 * docs/port/manifest/stubs/tenancy.csv.
 */

function BankingSettingsPanel() {
  markPortStub(
    "src/extensions/general/enable-banking/components/BankingSettingsPanel.tsx:default",
  );
  return null;
}

function CloudBackupCard() {
  markPortStub(
    "src/extensions/general/cloud-backup/components/CloudBackupCard.tsx:default",
  );
  return null;
}

function StripeSettingsPanel() {
  markPortStub(
    "src/extensions/general/stripe/components/StripeSettingsPanel.tsx:default",
  );
  return null;
}

function WooCommerceSettingsPanel() {
  markPortStub(
    "src/extensions/general/woocommerce/components/WooCommerceSettingsPanel.tsx:default",
  );
  return null;
}

function ShopifySettingsPanel() {
  markPortStub(
    "src/extensions/general/shopify/components/ShopifySettingsPanel.tsx:default",
  );
  return null;
}

function ZettleSettingsPanel() {
  markPortStub(
    "src/extensions/general/zettle/components/ZettleSettingsPanel.tsx:default",
  );
  return null;
}

const SETTINGS_PANELS: Record<string, ComponentType> = {
  "enable-banking": BankingSettingsPanel,
  "cloud-backup": CloudBackupCard,
  stripe: StripeSettingsPanel,
  woocommerce: WooCommerceSettingsPanel,
  shopify: ShopifySettingsPanel,
  zettle: ZettleSettingsPanel,
};

/**
 * Get the settings panel component for an extension.
 * Returns null if the extension has no registered settings panel.
 */
export function getSettingsPanel(extensionId: string): ComponentType | null {
  markPortStub(
    "src/lib/extensions/settings-panel-registry.tsx:getSettingsPanel",
  );
  return SETTINGS_PANELS[extensionId] ?? null;
}
