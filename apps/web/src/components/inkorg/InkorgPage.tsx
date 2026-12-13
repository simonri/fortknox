"use client";

import type { InkorgStartable } from "@/lib/inkorg/decision";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/inkorg/InkorgPage.tsx (documents.web.02), for the /inkorg route
 * (documents.web.01). Non-throwing, with the TS props: the route renders, the page itself arrives with
 * documents.web.02, which replaces this file. Row: docs/port/manifest/stubs/documents.csv.
 */
export function InkorgPage(_props: {
  startable: InkorgStartable;
  ownerAccount: string | null;
}) {
  markPortStub("src/components/inkorg/InkorgPage.tsx:InkorgPage");
  return null;
}
