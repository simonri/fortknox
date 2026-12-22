import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/collections/CustomerCollectionsExclusion.tsx (invoicing.web.08), "Skicka aldrig till inkasso" on the customer page: renders nothing until its owner ports it.
 * Row: docs/port/manifest/stubs/parties.csv.
 */
export function CustomerCollectionsExclusion(_props: {
  customerId: string;
  excluded: boolean;
  canWrite: boolean;
  onSaved: (excluded: boolean) => void;
}) {
  markPortStub(
    "src/components/collections/CustomerCollectionsExclusion.tsx:CustomerCollectionsExclusion",
  );
  return null;
}
