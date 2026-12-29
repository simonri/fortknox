// Types-only stub of Accounted's src/lib/company-lookup/types.ts (company_lookup.api.03): the lookup's answer, for the
// setup of a registered company (corporate.web.04). company_lookup replaces it with its port. Row:
// docs/port/manifest/stubs/corporate.csv.

/** Generic company lookup result: provider-agnostic. */
export interface CompanyLookupResult {
  companyName: string;
  isCeased: boolean;
  address: {
    street: string | null;
    postalCode: string | null;
    city: string | null;
  } | null;
  registration: { fTax: boolean; vat: boolean };
  bankAccounts: { type: string; accountNumber: string; bic: string | null }[];
  email: string | null;
  phone: string | null;
  sniCodes: { code: string; name: string }[];
  fiscalYear?: {
    startMonthDay: string | null;
    endMonthDay: string | null;
  } | null;
  /** Bolagsverket legal entity type code: "AB", "EF", "HB", "KB", etc. */
  legalEntityType?: string | null;
  /** Company registration date as a millisecond epoch. */
  registrationDate?: number | null;
}
