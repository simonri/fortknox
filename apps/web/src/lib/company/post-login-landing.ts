import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/company/post-login-landing.ts (tenancy.web.07), for the auth pages (auth.web.01).
 * Accounted asked GET /api/clients/landing and degraded to '/' on any failure; until tenancy ports it, every session
 * lands on '/', which is that degraded answer.
 */
export async function resolvePostLoginDestination(): Promise<"/clients" | "/"> {
  markPortStub(
    "src/lib/company/post-login-landing.ts:resolvePostLoginDestination",
  );
  return "/";
}
