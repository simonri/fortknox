import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/extensions/general/WhatsAppMark.tsx (integrations_core.web.05), the brand mark
 * on the settings connections list (ConnectionsSettingsContent, tenancy.web.01): renders nothing until the owner ports
 * the SVG. Row: docs/port/manifest/stubs/tenancy.csv.
 */

interface WhatsAppMarkProps {
  /** Edge length in px of the rounded tile. */
  size?: number;
  /** Accessible name. Omit when adjacent text already says "WhatsApp". */
  title?: string;
  className?: string;
}

export function WhatsAppMark(_props: WhatsAppMarkProps) {
  markPortStub(
    "src/components/extensions/general/WhatsAppMark.tsx:WhatsAppMark",
  );
  return null;
}
