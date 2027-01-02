"use client";

// Part of Accounted's src/components/pending-operations/OperationPreview.tsx (agent.web.03), for /pending (agent.web.01): the
// account names and the warning's words are ported; the preview itself throws until agent.web.03 brings the file whole.

import { createContext, type ReactNode } from "react";
import { useTranslations } from "use-intl";
import { PortStub } from "@/lib/port-stub";
import type { PendingOperation } from "@/types";
import type { ComplianceWarning } from "./vocabulary";

export interface OperationPreviewInput {
  operation_type: string;
  preview_data: PendingOperation["preview_data"];
  params?: PendingOperation["params"];
  status?: string;
}

/**
 * Account number -> account name, for the proposal previews. The value is
 * provided by whichever page owns the fetch lifecycle (/pending provides a
 * per-mount, per-company map; a consumer that provides nothing gets the
 * default {} and previews show the bare number, never a wrong name).
 */
export const AccountNamesContext = createContext<Record<string, string>>({});

export function useComplianceWarningText(): (
  warning: ComplianceWarning,
) => string {
  const t = useTranslations("pending");
  return (warning) =>
    warning.kind === "missing_underlag"
      ? t("warning_missing_underlag")
      : warning.text;
}

/** Stub (agent.web.03): what a staged operation does, field by field. */
export function OperationPreview(_props: {
  op: OperationPreviewInput;
  detail?: boolean;
  template?: boolean;
}): ReactNode {
  throw new PortStub(
    "src/components/pending-operations/OperationPreview.tsx:OperationPreview",
  );
}
