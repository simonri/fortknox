import { createTranslator } from "use-intl/core";
import { describe, expect, it } from "vitest";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";

/**
 * Port of Accounted's src/components/settings/__tests__/migration-reset-attestation.test.ts (tenancy.delta.05): the
 * two catalog cases. The third (the request schema refuses a request without the attestation, with the same reading)
 * reads CompanyMigrationResetSchema, which is the API's: it is
 * services/api/src/api/tests/tenancy/test_migration_reset_attestation.py.
 *
 * The "Gör om migrering" filing attestation (decision
 * 2026-10-18-migration-reset-attestation-reading, PH 185): it covers filings
 * made on the basis of the bookkeeping in Accounted, through any channel. A
 * company that still keeps its books in its previous system has filed from
 * that system, and the old wording ("från företaget, varken via ... eller på
 * annat sätt") asked it to attest something untrue before it could redo a
 * migration.
 */

const tSv = createTranslator({
  locale: "sv",
  messages: sv,
  namespace: "settings_company",
});
const tEn = createTranslator({
  locale: "en",
  messages: en,
  namespace: "settings_company",
});

describe("the migration reset filing attestation", () => {
  it("names the bookkeeping in the app as the basis, in Swedish", () => {
    const text = tSv("reset_confirm_no_filings", { appName: "Accounted" });
    expect(text).toBe(
      "Jag bekräftar att inga deklarationer, kontrolluppgifter, ROT/RUT-begäranden eller årsredovisningar " +
        "har lämnats in med bokföringen i Accounted som underlag, varken via Accounted eller på annat sätt.",
    );
    expect(text).not.toContain("från företaget");
  });

  it("names the same basis in English, still covering every channel", () => {
    const text = tEn("reset_confirm_no_filings", { appName: "Accounted" });
    expect(text).toContain("on the basis of the bookkeeping in Accounted");
    expect(text).toContain("through Accounted or otherwise");
    expect(text).not.toContain("for this company");
  });
});
