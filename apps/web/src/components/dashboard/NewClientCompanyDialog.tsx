import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/dashboard/NewClientCompanyDialog.tsx (reports.web.02), the "Nytt klientbolag"
 * confirm the cockpit's NewClientCompanyButton (tenancy.web.01) opens: renders nothing until the owner ports it.
 * Row: docs/port/manifest/stubs/tenancy.csv.
 */
export default function NewClientCompanyDialog(_props: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  markPortStub("src/components/dashboard/NewClientCompanyDialog.tsx:default");
  return null;
}
