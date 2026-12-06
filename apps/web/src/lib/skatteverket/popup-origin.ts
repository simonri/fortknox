import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/skatteverket/popup-origin.ts (skatteverket.api.06) isAllowedSkvPopupOrigin, which the
 * settings Skatteverket panel (SkatteverketConnectPanel, tenancy.web.01) checks the OAuth popup's message origin with;
 * skatteverket replaces it with the port. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function isAllowedSkvPopupOrigin(
  _eventOrigin: string,
  _windowOrigin: string,
): boolean {
  throw new PortStub(
    "src/lib/skatteverket/popup-origin.ts:isAllowedSkvPopupOrigin",
  );
}

/** isAllowedSkvPopupOrigin against this window, the check useOAuthPopup takes (copied at the pin, tenancy.delta.05). */
export function isSkvPopupOrigin(origin: string): boolean {
  return isAllowedSkvPopupOrigin(origin, window.location.origin);
}

/** What the Skatteverket callback page posts back to its opener. */
export type SkvPopupMessage = { type?: string; reason?: unknown };
