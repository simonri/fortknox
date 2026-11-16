import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/salary/TaxTableStatus.tsx (salary.web.03), which the settings salary section
 * (SalarySettingsContent, tenancy.web.01) renders: renders nothing until the owner ports the tax-table status. Row:
 * docs/port/manifest/stubs/tenancy.csv.
 */

interface Props {
  year?: number;
  compact?: boolean;
}

export function TaxTableStatus(_props: Props) {
  markPortStub("src/components/salary/TaxTableStatus.tsx:TaxTableStatus");
  return null;
}
