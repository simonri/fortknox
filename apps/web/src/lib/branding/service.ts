import { PortStub } from "@/lib/port-stub";

/**
 * Stub of the browser side of Accounted's src/lib/branding/service.ts (tenancy; the API side is
 * api.companies.branding_config), which RetentionNotice (web_shell.web.02) reads; tenancy replaces it with the web
 * branding source. Only the field the notice reads is typed here.
 */
export interface BrandingConfig {
  appName: string;
}

export function getBranding(): BrandingConfig {
  throw new PortStub("src/lib/branding/service.ts:getBranding");
}
