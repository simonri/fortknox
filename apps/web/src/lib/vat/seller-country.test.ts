import { describe, expect, it } from "vitest";
import { swedishVatNumberAbroad } from "@/lib/vat/seller-country";

/**
 * Pins the stub's swedishVatNumberAbroad to Accounted's src/lib/vat/__tests__/seller-country.test.ts at the pin
 * (RULINGS ruling 1): its swedishVatNumberAbroad assertions. The sellerCountry, countryFromAddress and looksForeign
 * cases wait for vat's port of the file.
 */
const ABROAD = "SE502012345601";
const HOME = "SE556677889901";

describe("a Swedish VAT number beside an address abroad", () => {
  const singapore = {
    vatNumber: ABROAD,
    address: "1 Example Road\nSingapore 123456\nSingapore",
  };

  it("names the address's country", () => {
    expect(swedishVatNumberAbroad(singapore)).toBe("SG");
    expect(
      swedishVatNumberAbroad({
        vatNumber: ABROAD,
        address: "One Microsoft Place, Dublin 18, Ireland",
      }),
    ).toBe("IE");
  });

  it("leaves a Swedish VAT number with a Swedish address, or none, Swedish", () => {
    expect(
      swedishVatNumberAbroad({
        vatNumber: HOME,
        address: "Storgatan 1, 111 22 Stockholm, Sverige",
      }),
    ).toBeNull();
    expect(
      swedishVatNumberAbroad({
        vatNumber: HOME,
        address: "Storgatan 1, 111 22 Stockholm",
      }),
    ).toBeNull();
    expect(swedishVatNumberAbroad({ vatNumber: HOME })).toBeNull();
  });

  it("reads the country code a Peppol delivery ends the address with", () => {
    expect(
      swedishVatNumberAbroad({
        vatNumber: ABROAD,
        address: "Hauptstr. 1, 10117 Berlin, DE",
      }),
    ).toBe("DE");
  });

  it("takes no country inside a Swedish address: a person, a street, or a country after Sweden", () => {
    for (const address of [
      "c/o Israel Andersson, Storgatan 1, 111 22 Stockholm",
      "Danmark 1, 755 91 Uppsala",
      "Mässans gata 1, 411 19 Göteborg, Sweden. Offices in Oslo, Norway",
    ]) {
      expect(swedishVatNumberAbroad({ vatNumber: HOME, address })).toBeNull();
    }
  });

  it.each([
    ["Example Strasse 2, Berlin, Germany 10117", "DE"],
    ["10 Example Road, London, United Kingdom SW1A 1AA", "GB"],
    ["1 Example Street, Dublin, Ireland D02 X285", "IE"],
    ["Voorbeeldstraat 1, Amsterdam, Netherlands 1011 AB.", "NL"],
    ["1 Example Way\nCupertino, CA\nUSA 95014-2083", "US"],
  ])(
    "lets a postcode follow the country, letters in it included: %s",
    (address, country) => {
      expect(swedishVatNumberAbroad({ vatNumber: ABROAD, address })).toBe(
        country,
      );
    },
  );

  it("takes no prose after a country for a postcode", () => {
    expect(
      swedishVatNumberAbroad({
        vatNumber: HOME,
        address: "Storgatan 1, 111 22 Stockholm, Norge AB",
      }),
    ).toBeNull();
    expect(
      swedishVatNumberAbroad({
        vatNumber: HOME,
        address: "Kina 5 12345 Ankeby",
      }),
    ).toBeNull();
  });

  it.each([
    ["10 Example Street, London EC1A 1BB, UK", "GB"],
    ["Office 1, Example Tower, Dubai, UAE", "AE"],
    ["1 Example Road, Central, Hong Kong SAR", "HK"],
    ["Voorbeeldstraat 1, 1011 AB Amsterdam, Nederland", "NL"],
    ["Calle Ejemplo 1, 28001 Madrid, España", "ES"],
    ["ul. Przykładowa 1, 00-001 Warszawa, Polska", "PL"],
    ["1 Jalan Contoh, 50000 Kuala Lumpur, Malaysia", "MY"],
    ["1 Example Road, Taipei 110, Taiwan", "TW"],
    ["1 Example Street, Riyadh 12345, Saudi Arabia", "SA"],
    ["1 Example Street, Doha, Qatar", "QA"],
    ["1 Example Street, 10117 Berlin, DEUTSCHLAND", "DE"],
  ])("reads %s as abroad", (address, country) => {
    expect(swedishVatNumberAbroad({ vatNumber: ABROAD, address })).toBe(
      country,
    );
  });

  it.each([
    ["1 Example Road, Singapore 123456, Tel +65 6123 4567", "SG"],
    ["1 Example Road\nSingapore 123456\n+65 6123 4567", "SG"],
    [
      "1 Example Road, Kuala Lumpur, Malaysia\nbilling@example.com\nwww.example.com",
      "MY",
    ],
    ["1 Example Street, Tel Aviv, Israel", "IL"],
  ])(
    "reads the country before a phone number, an e-mail or a web address that ends the address: %s",
    (address, country) => {
      expect(swedishVatNumberAbroad({ vatNumber: ABROAD, address })).toBe(
        country,
      );
    },
  );

  it.each([
    ["Example Ltd, Tel: +44 20 7946 0000, London, UK", "GB"],
    ["1 Example Road, Singapore 123456, Ph. +65 6123 4567", "SG"],
    [
      "1 Example Road, Kuala Lumpur, Malaysia, Email: billing@example.com",
      "MY",
    ],
    ["1 Example Road, Kuala Lumpur, Malaysia\nVAT: SE502012345601", "MY"],
    ["10 Example Street, London, U.K.", "GB"],
    ["Office 1, Dubai, U.A.E.", "AE"],
    ["Beispielstrasse 1, 8001 Zürich, Schweiz/Suisse", "CH"],
    ["Rue Exemple 1, 1000 Bruxelles, Belgique", "BE"],
    ["Eksempelveien 1, 0150 Oslo, Norway (NO)", "NO"],
    ["Beispielstr. 1, 10117 Berlin, Germany - DE", "DE"],
  ])(
    "reads %s, its country among contact details or written twice",
    (address, country) => {
      expect(swedishVatNumberAbroad({ vatNumber: ABROAD, address })).toBe(
        country,
      );
    },
  );

  it("reads a country beside a postcode in another script's digits", () => {
    expect(
      swedishVatNumberAbroad({
        vatNumber: ABROAD,
        address: "1 Example Street, Cairo\n١١٥١١ مصر",
      }),
    ).toBe("EG");
  });

  it("takes no floor, giro or box beside a number for a country code", () => {
    for (const address of [
      "Kungsgatan 12, 4 tr",
      "Storgatan 1, 111 22 Stockholm, 2 tr",
      "Storgatan 1, 111 22 Stockholm, BG 5050-1055",
      "Storgatan 1, 111 22 Stockholm, PG 12 34 56-7",
      "Storgatan 1, Pl 3",
    ]) {
      expect(swedishVatNumberAbroad({ vatNumber: HOME, address })).toBeNull();
    }
  });

  it("still takes no country from a Swedish address that ends in contact details or a town", () => {
    for (const address of [
      "Storgatan 1, 111 22 Stockholm, Tel 08-123 45 67",
      "Storgatan 1, Stockholm, 111 22",
      "Storgatan 1, 111 22 Stockholm, info@example.se",
      "Box 1, 755 91 Uppsala, SE",
    ]) {
      expect(swedishVatNumberAbroad({ vatNumber: HOME, address })).toBeNull();
    }
  });

  it("is about a Swedish number only: another state's number keeps its country", () => {
    expect(
      swedishVatNumberAbroad({
        vatNumber: "IE3668997OH",
        address: "San Francisco, CA 94107",
      }),
    ).toBeNull();
  });

  it("takes no country from a value that is not a Swedish VAT number (crm#1411)", () => {
    expect(
      swedishVatNumberAbroad({
        vatNumber: "SESL000D",
        address: "1 Example Road\nSingapore 123456",
      }),
    ).toBeNull();
  });
});
