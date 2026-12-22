import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/reminders/CustomerRemindersExclusion.tsx (invoicing.web.10), the "no reminders" switch on the customer page: renders nothing until its owner ports it.
 * Row: docs/port/manifest/stubs/parties.csv.
 */
export function CustomerRemindersExclusion(_props: {
  customerId: string;
  excluded: boolean;
  canWrite: boolean;
  onSaved: (excluded: boolean) => void;
}) {
  markPortStub(
    "src/components/reminders/CustomerRemindersExclusion.tsx:CustomerRemindersExclusion",
  );
  return null;
}
