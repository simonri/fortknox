import type { ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/reports/ReportExportMenu.tsx (reports.web.03), the "Exportera" menu the article,
 * customer and supplier registers (parties.web.01) render in their top bar: renders nothing until reports ports it,
 * so the register pages stay usable without their export menu. The types are copied. Row:
 * docs/port/manifest/stubs/parties.csv.
 */

/**
 * pdf/xlsx for reports; csv is additionally used by register exports; xml is the
 * Skatteverket eSKD momsdeklaration file.
 */
export type ExportMenuFormat = "pdf" | "xlsx" | "csv" | "xml";

/** The top-bar slot the menu portals into; FocusedReport renders it. */
export const REPORT_TOOLBAR_SLOT_ID = "report-toolbar-end";

export interface ReportExportItem {
  format: ExportMenuFormat;
  href: string;
}

export function ReportExportMenu(_props: {
  items?: ReportExportItem[];
  children?: ReactNode;
  size?: "default" | "sm" | "lg";
  variant?: "default" | "outline" | "ghost";
}) {
  markPortStub("src/components/reports/ReportExportMenu.tsx:ReportExportMenu");
  return null;
}
