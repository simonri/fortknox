import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/extensions/general/WhatsAppLinkPanel.tsx (integrations_core.web.05), the
 * WhatsApp link panel on /settings/whatsapp (WhatsAppSettingsContent, tenancy.web.07): renders nothing until the
 * owner ports it. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function WhatsAppLinkPanel() {
  markPortStub(
    "src/components/extensions/general/WhatsAppLinkPanel.tsx:WhatsAppLinkPanel",
  );
  return null;
}

export default WhatsAppLinkPanel;
