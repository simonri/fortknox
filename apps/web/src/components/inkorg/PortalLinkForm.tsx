"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of PortalLinkForm from Accounted's src/components/inkorg/PortalLinkForm.tsx (documents.web.02, part 2), with
 * its props, for InkorgPage and MissingFocusStage (part 1): it renders nothing and marks itself. The part that ports
 * the form replaces this file.
 */
export function PortalLinkForm(_props: {
  initialUrl?: string;
  onSave: (url: string) => Promise<boolean>;
  onCancel: () => void;
  onRemove?: () => Promise<void>;
  className?: string;
}) {
  markPortStub("src/components/inkorg/PortalLinkForm.tsx:PortalLinkForm");
  return null;
}
