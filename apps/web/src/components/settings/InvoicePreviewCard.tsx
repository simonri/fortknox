"use client";

import { Button } from "@fortknox/ui/components/button";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@fortknox/ui/components/dialog";
import { Skeleton } from "@fortknox/ui/components/skeleton";
import { Eye } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useLocale, useTranslations } from "use-intl";
import {
  PdfCanvasPreview,
  useDrawsPdfInPage,
} from "@/components/invoices/PdfCanvasPreview";
import { useCompany } from "@/contexts/CompanyContext";
import {
  type ErrorLocale,
  getErrorMessage,
} from "@/lib/errors/get-error-message";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { readPdfPreviewMeta } from "@/lib/invoices/editor/preview-request";
import { useCustomers } from "@/lib/reference-data/hooks";
import type { CompanySettings } from "@/types";

interface InvoicePreviewCardProps {
  settings: CompanySettings;
}

/**
 * Fortknox (tenancy.delta.04, at f55bc8614): PdfCanvasPreview is invoicing.web.09's stub until it lands (stubs
 * tenancy.csv), so useDrawsPdfInPage is false and every browser gets the <object> embed. Lucide's Eye for EyeIcon; Button size "sm" for "toolbar" and the dialog's width as
 * a class for size="wide" (kit gaps).
 */

export function InvoicePreviewCard({ settings }: InvoicePreviewCardProps) {
  const t = useTranslations("settings_invoicing_preview");
  const locale = useLocale() as ErrorLocale;
  const { company } = useCompany();
  const [open, setOpen] = useState(false);
  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  // The same PDF's bytes for PdfCanvasPreview, which cannot fetch the blob:
  // URL back under the app's connect-src (accounted#178).
  const [pdfBlob, setPdfBlob] = useState<Blob | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The preview renders without payment details (X-Invoice-Missing: payee)
  // instead of refusing: say what a real invoice would lack above the PDF.
  const [payeeNotice, setPayeeNotice] = useState<string | null>(null);
  const currentUrlRef = useRef<string | null>(null);
  // Safari and every iOS browser leave the <object> blank for a blob: PDF
  // (crm#1689): there the page draws the PDF itself.
  const drawsInPage = useDrawsPdfInPage();

  const sampleItemDescription = t("sample_item_description");
  // The sample invoice's customer: the first of the cached register.
  const { customers } = useCustomers();
  const sampleCustomerId = customers[0]?.id ?? null;

  useEffect(() => {
    if (!open || !company?.id) return;

    let cancelled = false;
    const controller = new AbortController();

    // Debounce so rapid settings toggles (PDF print options on the invoicing
    // page) don't burst-fire requests at /api/invoices/preview-pdf while the
    // dialog is open. AbortController still cancels any in-flight fetch.
    const timer = setTimeout(() => {
      run();
    }, 500);

    async function run() {
      setIsLoading(true);
      setError(null);

      try {
        // Non-momsregistrerade säljare ska inte få en exempel-rad med 25 %
        // VAT: förhandsvisningen är hårdkodad sample-data, inte ett val
        // användaren gjort, så vi följer settings.vat_registered direkt här
        // (till skillnad från /invoices/new som låter användaren välja och
        // bara varnar vid submit).
        const previewVatRate = settings.vat_registered === false ? 0 : 25;
        const response = await apiFetch("/invoices/preview-pdf", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          signal: controller.signal,
          body: JSON.stringify({
            customer_id: sampleCustomerId ?? undefined,
            // Sample number, the placeholder the route uses for its mock
            // customer. Without one the bank-app QR (and the Swish message)
            // cannot be built, so the preview beside "QR-kod på fakturan"
            // would never show the code a real invoice carries.
            invoice_number: "1",
            currency: "SEK",
            document_type: "invoice",
            items: [
              {
                description: sampleItemDescription,
                quantity: 1,
                unit: "st",
                unit_price: 1000,
                vat_rate: previewVatRate,
              },
            ],
          }),
        });

        if (!response.ok) {
          // The route answers with the structured envelope ({ error: { code,
          // message, details } }); the mapper reads it whole and says exactly
          // what is wrong. Wrapping
          // `body.error` in `new Error()` stringified the object and left only
          // the generic "Kunde inte hantera fakturan" fallback.
          const body: unknown = await response.json().catch(() => null);
          if (cancelled) return;
          setError(
            getErrorMessage(body ?? new Error(`HTTP ${response.status}`), {
              locale,
              context: "invoice",
              statusCode: response.status,
            }),
          );
          setIsLoading(false);
          return;
        }

        const { missing } = readPdfPreviewMeta(response.headers);
        const blob = await response.blob();
        if (cancelled) return;
        setPayeeNotice(
          missing.includes("payee")
            ? getErrorMessage(
                { error: { code: "INVOICE_SEND_PAYMENT_ACCOUNT_MISSING" } },
                { locale, context: "invoice" },
              )
            : null,
        );

        const url = URL.createObjectURL(blob);
        if (currentUrlRef.current) URL.revokeObjectURL(currentUrlRef.current);
        currentUrlRef.current = url;
        setBlobUrl(url);
        setPdfBlob(blob);
        setIsLoading(false);
      } catch (err) {
        if (cancelled) return;
        if (err instanceof Error && err.name === "AbortError") return;
        setError(getErrorMessage(err, { locale, context: "invoice" }));
        setIsLoading(false);
      }
    }

    return () => {
      cancelled = true;
      clearTimeout(timer);
      controller.abort();
    };
  }, [
    open,
    settings,
    company?.id,
    sampleItemDescription,
    locale,
    sampleCustomerId,
  ]);

  useEffect(() => {
    return () => {
      if (currentUrlRef.current) {
        URL.revokeObjectURL(currentUrlRef.current);
        currentUrlRef.current = null;
      }
    };
  }, []);

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      {/* The trigger sits in the settings top bar (the section header's
          action slot), so it takes the top bar's 32px outline button. */}
      <DialogTrigger asChild>
        <Button variant="outline" size="sm">
          <Eye className="h-4 w-4" aria-hidden />
          {t("preview_button")}
        </Button>
      </DialogTrigger>
      <DialogContent className="max-w-3xl">
        <DialogHeader>
          <DialogTitle>{t("title")}</DialogTitle>
        </DialogHeader>

        {isLoading && (
          <div className="space-y-2" aria-live="polite" aria-busy="true">
            <Skeleton className="h-[70vh] w-full rounded-lg" />
            <p className="text-xs text-muted-foreground">{t("loading")}</p>
          </div>
        )}

        {!isLoading && error && (
          <div className="flex h-[70vh] w-full items-center justify-center rounded-lg px-6 text-center bg-control shadow-raised">
            <p className="text-sm text-destructive">
              {t("error")}: {error}
            </p>
          </div>
        )}

        {!isLoading && !error && blobUrl && payeeNotice && (
          <p className="text-xs text-muted-foreground">{payeeNotice}</p>
        )}

        {!isLoading && !error && blobUrl && pdfBlob && drawsInPage && (
          <PdfCanvasPreview
            file={pdfBlob}
            fit="width"
            title={t("iframe_title")}
            className="h-[70vh] w-full"
            fallback={
              <p className="p-4 text-sm text-muted-foreground">
                {t("error")}:{" "}
                <a
                  href={blobUrl}
                  target="_blank"
                  rel="noreferrer"
                  className="underline"
                >
                  {t("iframe_title")}
                </a>
              </p>
            }
          />
        )}

        {!isLoading && !error && blobUrl && !drawsInPage && (
          // <object> + type="application/pdf" invokes Chrome's PDF plugin
          // directly. <iframe> went through Chrome's frame pipeline first
          // and intermittently surfaced "Det här innehållet har blockerats"
          // even with a permissive CSP. See AttachmentPreviewSheet.tsx for
          // the same workaround on journal entry attachments.
          // The fallback child is safe here only because this <object> is
          // created with it and unmounted for every new render (isLoading).
          // Chrome blanks a loaded PDF when a child is inserted later; see
          // EditorPreviewPane before reusing one node across renders.
          <object
            data={blobUrl}
            type="application/pdf"
            title={t("iframe_title")}
            className="w-full h-[70vh] rounded-lg bg-control shadow-raised"
          >
            <p className="p-4 text-sm text-muted-foreground">
              {t("error")}:{" "}
              <a
                href={blobUrl}
                target="_blank"
                rel="noreferrer"
                className="underline"
              >
                {t("iframe_title")}
              </a>
            </p>
          </object>
        )}
      </DialogContent>
    </Dialog>
  );
}
