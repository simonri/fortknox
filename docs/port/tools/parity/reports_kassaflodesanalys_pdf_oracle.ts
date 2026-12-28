/**
 * Oracle for the kassaflödesanalys PDF (reports.api.05, record_reports_kassaflodesanalys_pdf.py): KassaflodesanalysPDF as base64,
 * whose text the recorder extracts with pypdfium2.
 */

import { createRequire } from "node:module";
import { resolve } from "node:path";
import type * as ReactPdf from "@react-pdf/renderer";

type Row = Record<string, any>;

export async function renderPdf(
  report: Row,
  company: Row,
  generatedAt: string,
): Promise<string> {
  const { renderToBuffer }: typeof ReactPdf = createRequire(
    resolve(process.cwd(), "package.json"),
  )("@react-pdf/renderer");
  const { KassaflodesanalysPDF } = await import(
    "@/lib/reports/kassaflodesanalys-pdf-template"
  );
  const pdf = await renderToBuffer(
    KassaflodesanalysPDF({
      report: report as any,
      company: company as any,
      generatedAt,
    }),
  );
  return pdf.toString("base64");
}
