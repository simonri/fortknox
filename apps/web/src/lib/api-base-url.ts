const DEV_API_BASE_URL = "http://127.0.0.1:8100";

/** The Fortknox API's base URL: FORTKNOX_API_BASE_URL, or the local API in development. */
export function apiBaseUrl(): string {
  const configured = import.meta.env.FORTKNOX_API_BASE_URL;
  if (configured) return configured;
  if (import.meta.env.PROD) {
    throw new Error("FORTKNOX_API_BASE_URL must be set for production builds");
  }
  return DEV_API_BASE_URL;
}

/**
 * The absolute URL of an API route, for the calls that bypass the generated client (file downloads and the
 * browser helpers in lib/browser). `path` is the route's Fortknox path, Accounted's without `/api`
 * (`/settings/booking-templates/export`).
 */
export function apiUrl(path: string): string {
  return `${apiBaseUrl().replace(/\/+$/, "")}${path.startsWith("/") ? path : `/${path}`}`;
}
