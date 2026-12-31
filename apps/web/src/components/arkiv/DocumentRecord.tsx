"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/arkiv/DocumentRecord.tsx, the page of /arkiv/dokument/$id. Rendering it throws
 * until the second part of arkiv.web.01 ports it.
 */
export function DocumentRecord(_props: {
  documentId: string;
  initialPage?: number | null;
}): never {
  throw new PortStub("src/components/arkiv/DocumentRecord.tsx:DocumentRecord");
}
