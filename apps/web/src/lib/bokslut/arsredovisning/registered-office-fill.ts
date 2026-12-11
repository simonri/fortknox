// Stub of Accounted's src/lib/bokslut/arsredovisning/registered-office-fill.ts (closing.api.10) for the årsredovisning
// page (bookkeeping.delta.01). loadReportWithRegisteredOffice runs on every load, so it must not throw (markPortStub):
// it reads the report once and asks no register, as when the register had no säte. askRegisterForRegisteredOffice
// throws. Closing replaces it with its port. Row: docs/port/manifest/stubs/bookkeeping.csv.

import { markPortStub, PortStub } from "@/lib/port-stub";

/**
 * Asks the server to fetch a missing säte from the register and store it.
 * Resolves the säte that was stored, or null when none was.
 */
export async function askRegisterForRegisteredOffice(
  _fetchImpl: typeof fetch = fetch,
): Promise<string | null> {
  throw new PortStub(
    "src/lib/bokslut/arsredovisning/registered-office-fill.ts:askRegisterForRegisteredOffice",
  );
}

/** The report response as far as this module reads it. */
interface ReportBody {
  error?: unknown;
  data?: { company?: { registered_office?: string | null } } | null;
}

/**
 * Reads the report and, when it has no säte, asks the register before
 * anything is shown.
 */
export async function loadReportWithRegisteredOffice<
  Body extends ReportBody,
>(options: {
  loadReport: () => Promise<Body>;
  /** Resolves the säte the register filled in, or null. */
  askRegister: () => Promise<string | null>;
}): Promise<Body> {
  markPortStub(
    "src/lib/bokslut/arsredovisning/registered-office-fill.ts:loadReportWithRegisteredOffice",
  );
  return options.loadReport();
}
