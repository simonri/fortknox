/**
 * The brand of the host the app is served on, as Accounted's root layout resolved it per request
 * (resolveRequestBrand + toPublicBrand in src/app/layout.tsx) before handing it to the BrandProvider. The SPA reads it
 * from GET /brand (api.companies.brand_endpoints) once per page load: the host cannot change without one.
 *
 * Besides the client-safe brand, the layout read two things from the full brand row for the document head: the
 * favicon (brand.faviconUrl, first in the rel=icon order) and the font pair (getBrandFontPair(brand.fontKey), the
 * <html> --font-display/--font-body style). GET /brand carries both beside the brand.
 *
 * Fail open, as resolveBrandByHost did: a failed read is no brand, so the page renders the platform defaults rather
 * than an error. A failure is not remembered, so the next navigation asks again.
 */
import { hostBrand } from "@fortknox/client";
import { client } from "@/lib/client";
import type { PublicBrand } from "./public-brand";

/** fonts.ts BrandFontPair: the values of the --font-display and --font-body CSS variables. */
export interface BrandFontPair {
  display: string;
  body: string;
}

export interface HostBrand {
  /** toPublicBrand(brand), for the BrandProvider; null on a default or unknown host. */
  brand: PublicBrand | null;
  /** brand.faviconUrl: the square tab icon, preferred over the logo for rel=icon. */
  faviconUrl: string | null;
  /** getBrandFontPair(brand.fontKey): null for the default pair, an unknown key or no brand (no <html> style). */
  fontPair: BrandFontPair | null;
}

export const NO_HOST_BRAND: HostBrand = {
  brand: null,
  faviconUrl: null,
  fontPair: null,
};

type Fetch = (host: string) => Promise<HostBrand>;

const fetchHostBrand: Fetch = async (host) => {
  const { data, error } = await hostBrand({
    client,
    query: { host },
    // The route is public and the brand is the host's, not the visitor's: no credentials, so a signed-in visitor's
    // session gate (timeout, MFA step-up) can never stand between the login screen and its brand.
    credentials: "omit",
  });
  if (error !== undefined) throw error;
  const brand = data?.brand ?? null;
  if (brand === null) return NO_HOST_BRAND;
  return {
    brand,
    faviconUrl: data?.faviconUrl ?? null,
    fontPair: data?.fontPair ?? null,
  };
};

let pending: Promise<HostBrand> | null = null;

export function loadHostBrand(
  fetchBrand: Fetch = fetchHostBrand,
): Promise<HostBrand> {
  // The build's prerender has no host to brand: the shell carries the defaults until the browser loads.
  if (typeof window === "undefined") return Promise.resolve(NO_HOST_BRAND);
  if (pending) return pending;
  const read = fetchBrand(window.location.host).catch(() => {
    pending = null;
    return NO_HOST_BRAND;
  });
  pending = read;
  return read;
}

/** For tests: forget the page load's brand. */
export function resetHostBrand(): void {
  pending = null;
}
