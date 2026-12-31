"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/arkiv/UploadDrop.tsx, the drop zone ArkivHome opens. Rendering it throws until
 * the second part of arkiv.web.01 ports it.
 */
export function UploadDrop(_props: {
  onLanded?: () => void;
  className?: string;
}): never {
  throw new PortStub("src/components/arkiv/UploadDrop.tsx:UploadDrop");
}
