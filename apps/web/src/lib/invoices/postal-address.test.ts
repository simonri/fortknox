// Port of the pure cases of Accounted's src/lib/invoices/__tests__/postal-address.test.ts (its PDF and delivery address cases are invoicing's).
import { describe, expect, it } from "vitest";
import {
  addressHasState,
  formatPostalAddress,
  postalPlaceLine,
} from "./postal-address";

/** The place line the PDF printed before the order went by country. */
function previousPlaceLine(
  postal: string | null,
  city: string | null,
): string | null {
  return postal || city ? `${postal ?? ""} ${city ?? ""}`.trim() : null;
}

describe("postalPlaceLine", () => {
  it('keeps a Swedish address exactly as before: "postnummer ort"', () => {
    const cases: Array<[string | null, string | null]> = [
      ["111 22", "Stockholm"],
      ["11122", "Exempelstad"],
      ["111 22", null],
      [null, "Stockholm"],
      [null, null],
    ];
    for (const [postal, city] of cases) {
      expect(
        postalPlaceLine({ postal_code: postal, city, country: "SE" }),
      ).toBe(previousPlaceLine(postal, city));
    }
  });

  it("writes the rest of Europe the same way", () => {
    expect(
      postalPlaceLine({
        postal_code: "10115",
        city: "Exempelstadt",
        country: "DE",
      }),
    ).toBe("10115 Exempelstadt");
    expect(
      postalPlaceLine({ postal_code: "0150", city: "Provby", country: "NO" }),
    ).toBe("0150 Provby");
  });

  it('writes a US address "City, ST ZIP"', () => {
    expect(
      postalPlaceLine({
        postal_code: "98006",
        city: "Bellevue",
        address_state: "WA",
        country: "US",
      }),
    ).toBe("Bellevue, WA 98006");
  });

  it("puts the city first in the US also without a state", () => {
    expect(
      postalPlaceLine({
        postal_code: "98006",
        city: "Bellevue",
        country: "US",
      }),
    ).toBe("Bellevue 98006");
  });

  it("leaves out what a US address lacks", () => {
    expect(
      postalPlaceLine({ city: "Bellevue", address_state: "WA", country: "US" }),
    ).toBe("Bellevue, WA");
    expect(
      postalPlaceLine({
        postal_code: "98006",
        address_state: "WA",
        country: "US",
      }),
    ).toBe("WA 98006");
    expect(postalPlaceLine({ postal_code: "98006", country: "US" })).toBe(
      "98006",
    );
    expect(postalPlaceLine({ city: "Bellevue", country: "US" })).toBe(
      "Bellevue",
    );
    expect(
      postalPlaceLine({
        address_state: "  ",
        postal_code: "",
        city: null,
        country: "US",
      }),
    ).toBeNull();
  });

  it("reads the country as the form and old rows hold it", () => {
    expect(
      postalPlaceLine({
        postal_code: "98006",
        city: "Bellevue",
        address_state: "WA",
        country: "us",
      }),
    ).toBe("Bellevue, WA 98006");
    expect(
      postalPlaceLine({
        postal_code: "98006",
        city: "Bellevue",
        address_state: "WA",
        country: "USA",
      }),
    ).toBe("Bellevue, WA 98006");
  });

  it('writes a Canadian address "City, PROV POSTAL"', () => {
    expect(
      postalPlaceLine({
        postal_code: "K1A 0B1",
        city: "Ottawa",
        address_state: "ON",
        country: "CA",
      }),
    ).toBe("Ottawa, ON K1A 0B1");
  });

  it("keeps a state set elsewhere (only the API can) after the town", () => {
    expect(
      postalPlaceLine({
        postal_code: "2000",
        city: "Provstad",
        address_state: "NSW",
        country: "AU",
      }),
    ).toBe("2000 Provstad NSW");
  });
});

describe("addressHasState", () => {
  it("is the US and Canada", () => {
    expect(addressHasState("US")).toBe(true);
    expect(addressHasState("CA")).toBe(true);
    expect(addressHasState("us")).toBe(true);
    expect(addressHasState("SE")).toBe(false);
    expect(addressHasState("DE")).toBe(false);
    expect(addressHasState(null)).toBe(false);
    expect(addressHasState("")).toBe(false);
  });
});

describe("formatPostalAddress", () => {
  it('gives a Swedish block as before: street lines and "postnummer ort"', () => {
    expect(
      formatPostalAddress({
        address_line1: "Provgatan 1",
        address_line2: "Box 12",
        postal_code: "111 22",
        city: "Stockholm",
        country: "SE",
      }),
    ).toEqual(["Provgatan 1", "Box 12", "111 22 Stockholm"]);
  });

  it("gives a US block with the country line the caller prints", () => {
    expect(
      formatPostalAddress(
        {
          address_line1: "100 Example Ave",
          postal_code: "98006",
          city: "Bellevue",
          address_state: "WA",
          country: "US",
        },
        "USA",
      ),
    ).toEqual(["100 Example Ave", "Bellevue, WA 98006", "USA"]);
  });

  it("skips empty parts", () => {
    expect(
      formatPostalAddress(
        { address_line1: " ", address_line2: null, country: "SE" },
        null,
      ),
    ).toEqual([]);
  });
});
