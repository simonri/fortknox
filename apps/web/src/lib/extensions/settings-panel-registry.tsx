import { type ComponentType, lazy } from "react";

/**
 * Settings panel registry
 *
 * Maps extension IDs to dynamically imported settings panel components.
 * This allows the core settings page to render extension-provided settings
 * panels without directly importing from extension directories.
 *
 * Fortknox: next/dynamic becomes React.lazy (as in _generated/workspace-map.tsx), so the settings section that
 * renders a panel wraps it in Suspense. Each panel is its integration's own component (banking, import_export,
 * webshops), a throwing stub until that module ports it.
 */

const SETTINGS_PANELS: Record<string, ComponentType> = {
  "enable-banking": lazy(
    () =>
      import(
        "@/extensions/general/enable-banking/components/BankingSettingsPanel"
      ),
  ),
  "cloud-backup": lazy(
    () =>
      import("@/extensions/general/cloud-backup/components/CloudBackupCard"),
  ),
  stripe: lazy(
    () => import("@/extensions/general/stripe/components/StripeSettingsPanel"),
  ),
  woocommerce: lazy(
    () =>
      import(
        "@/extensions/general/woocommerce/components/WooCommerceSettingsPanel"
      ),
  ),
  shopify: lazy(
    () =>
      import("@/extensions/general/shopify/components/ShopifySettingsPanel"),
  ),
  zettle: lazy(
    () => import("@/extensions/general/zettle/components/ZettleSettingsPanel"),
  ),
};

/**
 * Get the settings panel component for an extension.
 * Returns null if the extension has no registered settings panel.
 */
export function getSettingsPanel(extensionId: string): ComponentType | null {
  return SETTINGS_PANELS[extensionId] ?? null;
}
