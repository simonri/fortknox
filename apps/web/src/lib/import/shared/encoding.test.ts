import { describe, expect, it } from "vitest";
import { prepareContent } from "./encoding";

/** Text whose UTF-8 bytes were read as Windows-1252. */
const doubleEncoded = (text: string) =>
  new TextDecoder("windows-1252").decode(new TextEncoder().encode(text));

describe("prepareContent", () => {
  it.each([
    ["\ufeffDatum;Text\r\n1;2\r3", "Datum;Text\n1;2\n3"],
    ["ï»¿Datum", "Datum"],
    ["sep=;\nDatum;Text", "Datum;Text"],
    ["sep=ab\nDatum", "sep=ab\nDatum"],
    [doubleEncoded("GÖTEBORG, MALMÖ, Årets köp"), "GÖTEBORG, MALMÖ, Årets köp"],
    ["CHÂTEAU köp", "CHÂTEAU köp"],
  ])("reads %j", (content, prepared) => {
    expect(prepareContent(content)).toBe(prepared);
  });
});
