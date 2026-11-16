/**
 * The brand of the host the app is served on, as Accounted's root layout resolved it per request
 * (resolveRequestBrand + toPublicBrand in src/app/layout.tsx) before handing it to the BrandProvider. The SPA reads it
 * from GET /brand (api.companies.brand_endpoints) once per page load: the host cannot change without one.
 *
 * Fail open, as resolveBrandByHost did: a failed read is no brand, so the page renders the platform defaults rather
 * than an error. A failure is not remembered, so the next navigation asks again.
 */
import { hostBrand } from "@fortknox/client";
import { client } from "@/lib/client";
import type { PublicBrand } from "./public-brand";

type Fetch = (host: string) => Promise<PublicBrand | null>;

const fetchHostBrand: Fetch = async (host) => {
  const { data, error } = await hostBrand({
    client,
    query: { host },
    // The route is public and the brand is the host's, not the visitor's: no credentials, so a signed-in visitor's
    // session gate (timeout, MFA step-up) can never stand between the login screen and its brand.
    credentials: "omit",
  });
  if (error !== undefined) throw error;
  return data?.brand ?? null;
};

let pending: Promise<PublicBrand | null> | null = null;

export function loadHostBrand(
  fetchBrand: Fetch = fetchHostBrand,
): Promise<PublicBrand | null> {
  // The build's prerender has no host to brand: the shell carries the defaults until the browser loads.
  if (typeof window === "undefined") return Promise.resolve(null);
  if (pending) return pending;
  const read = fetchBrand(window.location.host).catch(() => {
    pending = null;
    return null;
  });
  pending = read;
  return read;
}

/** For tests: forget the page load's brand. */
export function resetHostBrand(): void {
  pending = null;
}
