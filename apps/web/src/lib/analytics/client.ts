import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/analytics/client.ts captureBoundaryError (platform.api.09), called by the dashboard and
 * global error boundaries (web_shell.delta.01). The real one sends the exception to PostHog Error Tracking; it never
 * throws and never affects the boundary that reported it, so the stub is a no-op until the owner ports it.
 */
export function captureBoundaryError(
  _error: unknown,
  _boundary: string,
  _autoReload = false,
): void {
  markPortStub("src/lib/analytics/client.ts:captureBoundaryError");
}
