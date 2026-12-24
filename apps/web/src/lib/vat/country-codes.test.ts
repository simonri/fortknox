import { describe, expect, it } from "vitest";
import { COUNTRY_OPTIONS, getCountryOptions } from "./country-codes";

// The rest of Accounted's country-codes.test.ts runs against api/vat/country_codes.py; only the forms call this.
describe("getCountryOptions", () => {
  it("lists every option once with Sweden first, sorted by the locale name", () => {
    const sv = getCountryOptions("sv");
    expect(sv[0].code).toBe("SE");
    expect(new Set(sv.map((o) => o.code)).size).toBe(COUNTRY_OPTIONS.length);
    const rest = sv.slice(1).map((o) => o.name);
    expect(rest).toEqual([...rest].sort(new Intl.Collator("sv").compare));
    expect(getCountryOptions("en")[0].code).toBe("SE");
  });
});
