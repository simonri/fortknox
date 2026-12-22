import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/invoices/autogiro/CustomerAutogiroSection.tsx (invoicing.web.10), the customer page's autogiro mandates: renders nothing until its owner ports it.
 * Row: docs/port/manifest/stubs/parties.csv.
 */
export function CustomerAutogiroSection(_props: {
  customerId: string;
  canWrite: boolean;
}) {
  markPortStub(
    "src/components/invoices/autogiro/CustomerAutogiroSection.tsx:CustomerAutogiroSection",
  );
  return null;
}
