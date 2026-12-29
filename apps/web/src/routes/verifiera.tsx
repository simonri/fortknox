import { createFileRoute } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import { VerifyPage } from "@/components/signing/VerifyPage";
import { useDashboardTabTitle } from "@/lib/dashboard/tab-title";

/**
 * Public, no account: whoever holds a PDF signed through Fortknox checks it
 * here. The file never leaves the browser; only its SHA-256 is sent.
 *
 * Port of Accounted's src/app/verifiera/page.tsx (and its layout.tsx, which only handed the page the full message
 * catalog; the root provider has it here).
 */
export const Route = createFileRoute("/verifiera")({
  component: VerifieraPage,
  head: () => ({
    meta: [
      { title: "Kontrollera ett signerat dokument" },
      {
        name: "description",
        content:
          "Se om en PDF är kopian som signerades med BankID, vem som skrev under och när.",
      },
    ],
  }),
});

function VerifieraPage() {
  const t = useTranslations("verify_page");
  useDashboardTabTitle(t("meta_title"));
  return <VerifyPage />;
}
