import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/browser/stale-deploy.ts installStaleDeployListener (web_shell.api.02), called by
 * lib/analytics/instrumentation-client.ts at boot (platform.delta.01): installs nothing and returns a no-op
 * uninstall, so the stale-deploy reload prompt is absent until the owner ports it. It must not throw: it runs before
 * the router renders, and a throw there would blank the app.
 */
export function installStaleDeployListener(_win: Window): () => void {
  markPortStub("src/lib/browser/stale-deploy.ts:installStaleDeployListener");
  return () => {};
}
