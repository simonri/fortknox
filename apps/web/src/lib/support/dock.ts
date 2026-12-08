import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/support/dock.ts (workspace.web.02): the support panel docked in the corner of the app.
 * SupportLink (web_shell.delta.02) asks it to open before opening its own dialog. The dock is not ported, so no page
 * has one mounted, and `openSupportDock` answers false as Accounted's does on a page without a dock: the door opens its
 * dialog. The workspace module replaces this file with the port and closes its row in stubs/web_shell.csv.
 */
export function openSupportDock(
  _request: { subject?: string } = {},
  _hasRoom?: boolean,
): boolean {
  markPortStub("src/lib/support/dock.ts:openSupportDock");
  return false;
}
