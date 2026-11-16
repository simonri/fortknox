import type { MailCallbackCode } from "@/components/extensions/general/mail-connections";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/extensions/general/MailConnectionsPanel.tsx (integrations_core.web.05), the
 * Gmail connections panel on /settings/mail (MailSettingsContent, tenancy.web.07): renders nothing until the owner
 * ports it. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function MailConnectionsPanel(_props: {
  /** A callback outcome the panel explains (denied, missing scope, …); "connected" is the section's toast instead. */
  notice: Exclude<MailCallbackCode, "connected"> | null;
}) {
  markPortStub(
    "src/components/extensions/general/MailConnectionsPanel.tsx:MailConnectionsPanel",
  );
  return null;
}
