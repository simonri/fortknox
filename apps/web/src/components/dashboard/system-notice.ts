import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/dashboard/system-notice.ts parseSystemNoticeUntil (reports.web.02), called by the
 * dashboard shell on every render (web_shell.web.01): no notice (null) until the owner ports it.
 */
export function parseSystemNoticeUntil(
  _raw: string | undefined | null,
  _now: number = Date.now(),
): number | null {
  markPortStub(
    "src/components/dashboard/system-notice.ts:parseSystemNoticeUntil",
  );
  return null;
}
