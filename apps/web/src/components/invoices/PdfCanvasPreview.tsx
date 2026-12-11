import type { ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/invoices/PdfCanvasPreview.tsx (invoicing.web.09), the in-page PDF renderer for
 * Safari and iOS (crm#1689). `useDrawsPdfInPage` answers false, its server and hydration value, so callers keep the
 * <object> embed until the owner ports the renderer. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function useDrawsPdfInPage(): boolean {
  return false;
}

interface PdfCanvasPreviewProps {
  file: Blob;
  fit: "page" | "width";
  title: string;
  className?: string;
  fallback?: ReactNode;
}

export function PdfCanvasPreview(_props: PdfCanvasPreviewProps) {
  markPortStub("src/components/invoices/PdfCanvasPreview.tsx:PdfCanvasPreview");
  return null;
}
