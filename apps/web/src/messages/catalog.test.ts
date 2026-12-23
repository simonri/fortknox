import fs from "node:fs";
import path from "node:path";
import { createTranslator, type IntlError, IntlErrorCode } from "use-intl/core";
import { describe, expect, it } from "vitest";

/**
 * The English (web_shell.web.04) and Swedish (web_shell.web.05) catalogs, copied from Accounted by
 * docs/port/tools/port_messages.py with Fortknox branding in the values and the keys untouched. Accounted had no test
 * of its own for the files; these pin what the port must keep: every message still parses as ICU for use-intl, the
 * branding rules held, the wire identifiers (PLAN 1 decision 2) survived, and both locales carry the same keys.
 */

function readCatalog(locale: "en" | "sv"): Record<string, unknown> {
  return JSON.parse(
    fs.readFileSync(path.join(__dirname, `${locale}.json`), "utf8"),
  ) as Record<string, unknown>;
}

const catalog = readCatalog("en");

function stringLeaves(
  node: unknown,
  prefix = "",
  out: Array<[string, string]> = [],
): Array<[string, string]> {
  if (typeof node === "string") out.push([prefix, node]);
  else if (Array.isArray(node))
    for (const [i, v] of node.entries())
      stringLeaves(v, `${prefix}[${i}]`, out);
  else if (node && typeof node === "object")
    for (const [k, v] of Object.entries(node))
      stringLeaves(v, prefix ? `${prefix}.${k}` : k, out);
  return out;
}

const leaves = stringLeaves(catalog);

describe("messages/en.json", () => {
  it("keeps Accounted's namespaces and size", () => {
    // 304 at f55bc8614, plus 13 namespaces only the previous pin had, carried by port_messages.py until the module
    // delta chunks close (DECISIONS web_shell.delta.04).
    expect(Object.keys(catalog)).toHaveLength(317);
    expect(leaves.length).toBeGreaterThan(10000);
    expect(Object.keys(catalog)).toEqual(
      expect.arrayContaining(["common", "nav", "invoices", "settings"]),
    );
  });

  it("parses every message as ICU", () => {
    const invalid: string[] = [];
    const t = createTranslator({
      locale: "en",
      messages: catalog as never,
      timeZone: "Europe/Stockholm",
      onError: (error: IntlError) => {
        if (error.code === IntlErrorCode.INVALID_MESSAGE)
          invalid.push(error.message);
      },
      getMessageFallback: ({ key }) => key,
    });
    for (const [key] of leaves) {
      if (key.includes("[")) continue; // array entries are read with t.raw
      (t as unknown as (k: string) => string)(key);
    }
    expect(invalid).toEqual([]);
  });

  it("says Fortknox where Accounted named itself", () => {
    const values = leaves.map(([, v]) => v);
    const leftover = values.filter((v) =>
      /accounted|gnubok/i.test(
        v.replace(/\baccounted_[a-z_]+|\bgnubok_sk_|\baccounted for\b/g, ""),
      ),
    );
    expect(leftover).toEqual([]);
    expect(values.some((v) => v.includes("accounted.se"))).toBe(false);
    expect(values).toContain("Fortknox support");
    expect(values).toContain("Create an account on Fortknox");
    expect(values).toContain("View on fortknox.example");
    expect(values).toContain(
      "Set FORTKNOX_CONNECTOR_KEY in the environment and restart the instance.",
    );
  });

  it("carries keys only the previous pin had while base-pin components read them", () => {
    // invoice_review left the catalog at f55bc8614 and goes with --no-carry (DECISIONS web_shell.delta.04); its last
    // reader, InvoiceReviewContent, went in invoicing.delta.05.
    const carried = Object.fromEntries(leaves);
    expect(carried["invoice_review.vat_at_rate"]).toBe("VAT {rate}%");
  });

  it("keeps wire identifiers and lookup keys", () => {
    expect(
      leaves.some(([, v]) => v === "replace gnubok_sk_... with your key"),
    ).toBe(true);
    // Keys are identifiers components look up; only values are rebranded.
    expect(leaves.some(([k]) => k.endsWith(".tab_accounted"))).toBe(true);
    expect(leaves.some(([k]) => k.endsWith(".source_accounted"))).toBe(true);
  });
});

const svCatalog = readCatalog("sv");
const svLeaves = stringLeaves(svCatalog);

describe("messages/sv.json", () => {
  it("keeps Accounted's namespaces and size", () => {
    // 304 at f55bc8614, plus 13 namespaces only the previous pin had, carried by port_messages.py until the module
    // delta chunks close (DECISIONS web_shell.delta.04).
    expect(Object.keys(svCatalog)).toHaveLength(317);
    expect(svLeaves.length).toBeGreaterThan(10000);
    expect(Object.keys(svCatalog)).toEqual(
      expect.arrayContaining(["common", "nav", "invoices", "settings"]),
    );
  });

  it("carries the same keys as the English catalog", () => {
    // sv is DEFAULT_LOCALE: a key only en.json had would render as its path for Swedish users.
    expect(svLeaves.map(([k]) => k).sort()).toEqual(
      leaves.map(([k]) => k).sort(),
    );
  });

  it("parses every message as ICU", () => {
    const invalid: string[] = [];
    const t = createTranslator({
      locale: "sv",
      messages: svCatalog as never,
      timeZone: "Europe/Stockholm",
      onError: (error: IntlError) => {
        if (error.code === IntlErrorCode.INVALID_MESSAGE)
          invalid.push(error.message);
      },
      getMessageFallback: ({ key }) => key,
    });
    for (const [key] of svLeaves) {
      if (key.includes("[")) continue; // array entries are read with t.raw
      (t as unknown as (k: string) => string)(key);
    }
    expect(invalid).toEqual([]);
  });

  it("says Fortknox where Accounted named itself", () => {
    const values = svLeaves.map(([, v]) => v);
    const leftover = values.filter((v) =>
      /accounted|gnubok/i.test(
        v.replace(/\baccounted_[a-z_]+|\bgnubok_sk_/g, ""),
      ),
    );
    expect(leftover).toEqual([]);
    expect(values.some((v) => v.includes("accounted.se"))).toBe(false);
    expect(values).toContain("Fortknox support");
    expect(values).toContain("Skapa konto på Fortknox");
    expect(values).toContain("Visa på fortknox.example");
    expect(values).toContain(
      "Sätt FORTKNOX_CONNECTOR_KEY i miljön och starta om instansen.",
    );
    // The genitive "Accounteds" becomes "Fortknox": a name ending in x takes no genitive s in Swedish.
    expect(values).toContain(
      "Skicka koden till Fortknox nummer från det mobilnummer du vill koppla.",
    );
    expect(values.some((v) => /Fortknoxs\b/i.test(v))).toBe(false);
  });

  it("keeps wire identifiers and lookup keys", () => {
    expect(
      svLeaves.some(([, v]) => v === "byt gnubok_sk_... mot din nyckel"),
    ).toBe(true);
    expect(svLeaves.some(([k]) => k.endsWith(".tab_accounted"))).toBe(true);
    expect(svLeaves.some(([k]) => k.endsWith(".source_accounted"))).toBe(true);
  });
});
