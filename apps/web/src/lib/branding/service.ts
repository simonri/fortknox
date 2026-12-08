/**
 * Branding Service, browser side (port of Accounted's src/lib/branding/service.ts; the API side is
 * api.companies.branding_config, tenancy.api.02).
 *
 * Provides whitelabel-friendly branding values (app name, support emails,
 * asset paths, theme colors) with three-tier resolution:
 *
 *   defaults  <  env vars  <  extension override
 *
 * Fortknox: the defaults are Fortknox's own, the same values as branding_config._defaults (PLAN 1: user-visible
 * branding says Fortknox). Accounted's client-readable NEXT_PUBLIC_BRANDING_* variables have no browser counterpart:
 * the browser bundle carries only FORTKNOX_* variables (vite envPrefix), and a branded host's values reach the page
 * through the per-request brand (brand-context.tsx), so this tier reads FORTKNOX_FRONTEND_URL for the app URL only.
 * registerBrandingService() is the override tier a fork's own values use.
 */

export interface BrandingConfig {
  // Identity
  appName: string;
  appDescription: string;
  legalEntity: string;

  // Contact
  supportEmail: string;
  privacyEmail: string;
  securityEmail: string;

  // The address auth mail is sent from. Used to build the `from:` query on the "check your email" screen's mail
  // deep link.
  authEmailFrom: string;

  // URLs
  appUrl: string;

  // Asset paths
  logoPath: string;
  faviconPath: string;
  appleTouchIconPath: string;
  pwaIconBasePath: string;

  // Colors
  themeColor: string;
  manifestThemeColor: string;
  manifestBackgroundColor: string;

  // Navigation
  hiddenNavHrefs: string[];
  /**
   * Sidebar density. `'standard'` renders the original full sidebar with
   * every nav group at equal weight. `'slim'` renders an AI-first layout:
   * four primary destinations (Översikt, Transaktioner, Fakturor, Anna)
   * are visible at full weight, every other group is collapsed and muted,
   * and Inställningar/Hjälp/Logga ut move into a profile dropdown.
   * Set per-brand; default `'standard'` so self-hosted is unchanged.
   */
  navDensity: "standard" | "slim";
}

/**
 * The default brand mark (Accounted head DEFAULT_LOGO_PATH, here Fortknox's favicon), which StandaloneBrand inverts in
 * dark mode. Added ahead of tenancy's delta for web_shell.delta.02 (stub row web:apps/web/src/lib/branding/service.ts
 * DEFAULT_LOGO_PATH).
 */
export const DEFAULT_LOGO_PATH = "/favicon.svg";

const DEFAULT_BRANDING: BrandingConfig = {
  appName: "Fortknox",
  appDescription: "Ekonomihantering",
  legalEntity: "Fortknox",
  supportEmail: "support@fortknox.example",
  privacyEmail: "privacy@fortknox.example",
  securityEmail: "security@fortknox.example",
  authEmailFrom: "noreply@fortknox.example",
  appUrl: "https://app.fortknox.example",
  // The visible brand mark renders as text via <BrandWordmark>; this image
  // path is the fallback for any surface still using an image.
  logoPath: DEFAULT_LOGO_PATH,
  faviconPath: "/favicon.svg",
  appleTouchIconPath: "/icons/icon-192.png",
  pwaIconBasePath: "/icons",
  // Initial browser-chrome color (iOS status bar / Android address bar).
  // Matches light --background.
  themeColor: "#ffffff",
  manifestThemeColor: "#1a1a1a",
  manifestBackgroundColor: "#ffffff",
  hiddenNavHrefs: [],
  navDensity: "standard",
};

let _override: Partial<BrandingConfig> = {};

export function registerBrandingService(
  partial: Partial<BrandingConfig>,
): void {
  _override = { ...partial };
}

export function getBranding(): BrandingConfig {
  return {
    ...DEFAULT_BRANDING,
    ...readEnvOverrides(),
    ..._override,
  };
}

function readEnvOverrides(): Partial<BrandingConfig> {
  const o: Partial<BrandingConfig> = {};
  const appUrl = import.meta.env.FORTKNOX_FRONTEND_URL;
  if (appUrl) o.appUrl = appUrl;
  return o;
}
