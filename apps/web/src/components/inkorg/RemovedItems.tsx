"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of RemovedItemsLink from Accounted's src/components/inkorg/RemovedItems.tsx (documents.web.02), with its
 * props: "Senast borttagna", the link to the items removed from the inbox and the dialog that puts one back
 * (POST /api/inkorg/items/restore), which documents has not ported. The inbox toolbar mounts it on every render,
 * so it renders nothing and marks itself instead of throwing; documents replaces this file with the port.
 */
export function RemovedItemsLink(_props: {
  /** An item is back in the inbox: the page reads its list again. */
  onRestored: () => void | Promise<void>;
  className?: string;
}) {
  markPortStub("src/components/inkorg/RemovedItems.tsx:RemovedItemsLink");
  return null;
}
