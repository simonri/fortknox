/**
 * Oracle for the operational reports' PDFs and the personnummer mask (reports.api.06, the reskontra by
 * reports.api.07, record_reports_operational.py). The PDFs come
 * back as base64, whose text the recorder extracts with pypdfium2.
 */

import { createRequire } from "node:module";
import { resolve } from "node:path";
import type * as ReactPdf from "@react-pdf/renderer";
import {
  maskOwnerPersonnummer,
  redactPersonnummer,
} from "@/lib/reports/owner-identity-mask";

type Row = Record<string, any>;

export async function renderPdf(
  kind:
    | "BalansrapportPDF"
    | "ResultatrapportPDF"
    | "DimensionCrossPDF"
    | "ReskontraPDF",
  props: Row,
): Promise<string> {
  const { renderToBuffer }: typeof ReactPdf = createRequire(
    resolve(process.cwd(), "package.json"),
  )("@react-pdf/renderer");
  const templates: Row = await import(
    kind === "ReskontraPDF"
      ? "@/lib/reports/reskontra-pdf-template"
      : "@/lib/reports/operational-report-pdf-template"
  );
  return (await renderToBuffer(templates[kind](props))).toString("base64");
}

export const redact = (value: unknown, personnummer: string | null) => ({
  masked: maskOwnerPersonnummer(personnummer),
  redacted: redactPersonnummer(value, personnummer),
});
