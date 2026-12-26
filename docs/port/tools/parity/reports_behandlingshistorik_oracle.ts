/**
 * Oracle for the behandlingshistorik's categories and PDF (reports.api.03): BehandlingshistorikPDF rendered by react-pdf as
 * base64, whose text record_reports_behandlingshistorik.py extracts with pypdfium2, and the category labels in order. Nothing
 * here is Accounted code beyond what it imports.
 */

import { createRequire } from "node:module";
import type * as ReactPdf from "@react-pdf/renderer";
import {
  BehandlingshistorikPDF,
  pdfText,
} from "@/lib/reports/behandlingshistorik-pdf-template";
import {
  BEHANDLINGSHISTORIK_CATEGORIES,
  BEHANDLINGSHISTORIK_CATEGORY_LABELS,
  type BehandlingshistorikReport,
} from "@/lib/reports/behandlingshistorik-types";

const { renderToBuffer }: typeof ReactPdf = createRequire(
  `${process.cwd()}/package.json`,
)("@react-pdf/renderer");

export const printed = (value: string) => pdfText(value);

export const categoryLabels = () =>
  BEHANDLINGSHISTORIK_CATEGORIES.map((c) => [
    c,
    BEHANDLINGSHISTORIK_CATEGORY_LABELS[c],
  ]);

export const renderPdf = async (report: BehandlingshistorikReport) =>
  (await renderToBuffer(BehandlingshistorikPDF({ report }))).toString("base64");
