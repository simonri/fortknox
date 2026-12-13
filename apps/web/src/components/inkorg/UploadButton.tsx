"use client";

import type { ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of UploadButton and useInboxUpload from Accounted's src/components/inkorg/UploadButton.tsx (documents.web.02,
 * part 2), with their shapes, for InkorgPage (part 1): the upload sends nothing (no file counts as sent or failed),
 * the button renders nothing, and both mark themselves. The part that ports Ladda upp replaces this file.
 */
export function useInboxUpload(_onUploaded: () => Promise<void>): {
  input: ReactNode;
  pick: () => void;
  upload: (files: File[]) => Promise<{ sent: number; failed: number }>;
  progress: { done: number; total: number } | null;
  label: string;
} {
  markPortStub("src/components/inkorg/UploadButton.tsx:useInboxUpload");
  return {
    input: null,
    pick: () => {},
    upload: async () => ({ sent: 0, failed: 0 }),
    progress: null,
    label: "",
  };
}

export type InboxUpload = ReturnType<typeof useInboxUpload>;

export function UploadButton(_props: { upload: InboxUpload }) {
  markPortStub("src/components/inkorg/UploadButton.tsx:UploadButton");
  return null;
}
