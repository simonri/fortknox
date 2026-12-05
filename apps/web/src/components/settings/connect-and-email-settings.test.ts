import { describe, expect, it } from "vitest";
import {
  CONNECT_TARGETS,
  connectOpenHref,
  connectSnippet,
} from "@/components/settings/ConnectClientDialog";
import {
  buildDisplay,
  normalize,
  toOverrides,
} from "@/components/settings/InvoiceEmailTextsSettings";
import {
  INVOICE_EMAIL_DEFAULT_TEXTS,
  INVOICE_EMAIL_PLACEHOLDER_KEYS,
} from "@/lib/email/invoice-templates";
import {
  EMAIL_PATTERN,
  MAX_INVOICE_EMAIL_COPY_RECIPIENTS,
  parseInvoiceRecipientText,
} from "@/lib/invoices/email-recipients";
import {
  claudeConnectorLink,
  mcpServerUrl,
  sideDoorServerUrl,
} from "@/lib/onboarding/checklist";

/**
 * Fortknox-only cases (Accounted had no test for these tenancy.web.03 components): the MCP URLs and snippets the
 * connect dialog hands out, the web copies of the invoice-template and recipient values, and the email-texts
 * editor's override diffing.
 */

// The MCP resource URL as GET /v1/mcp-connector answers it (settings.MCP_RESOURCE_URL).
const API = "https://api.fortknox.example/mcp";
const MCP = `${API}?tool_namespace=accounted`;

describe("MCP server URL (web copy of onboarding's checklist.ts)", () => {
  it("builds on the MCP resource URL with Accounted's query", () => {
    expect(mcpServerUrl({ origin: API, client: "cursor" })).toBe(
      `${MCP}&client=cursor`,
    );
    expect(
      mcpServerUrl({ origin: `${API}/`, client: "gemini", eagerAuth: true }),
    ).toBe(`${MCP}&client=gemini&auth=required`);
  });

  it("gives Grok the eager flag and ChatGPT the lazy URL", () => {
    expect(sideDoorServerUrl({ origin: API, door: "grok" })).toBe(
      `${MCP}&client=grok&auth=required`,
    );
    expect(sideDoorServerUrl({ origin: API, door: "chatgpt" })).toBe(
      `${MCP}&client=chatgpt`,
    );
  });

  it("prefills claude.ai's add-connector dialog", () => {
    expect(claudeConnectorLink({ origin: API, appName: "Fortknox" })).toBe(
      "https://claude.ai/customize/connectors?modal=add-custom-connector" +
        "&connectorName=Fortknox" +
        `&connectorUrl=${encodeURIComponent(`${MCP}&client=claude-connector&auth=required`)}`,
    );
  });
});

describe("ConnectClientDialog snippets", () => {
  it("offers the eight targets in display order", () => {
    expect(CONNECT_TARGETS).toEqual([
      "claude",
      "chatgpt",
      "grok",
      "gemini",
      "copilot",
      "claude-code",
      "cursor",
      "other",
    ]);
  });

  it("keeps the bridge's wire identifiers in the Claude Desktop config", () => {
    // Mode 1 is Team/Enterprise, which copies nothing: the owner's connector is already there.
    expect(connectSnippet("claude", 1, API)).toBeNull();
    const snippet = connectSnippet("claude", 2, API) ?? "";
    expect(JSON.parse(snippet)).toEqual({
      mcpServers: {
        fortknox: {
          command: "npx",
          args: ["-y", "accounted-mcp"],
          env: {
            ACCOUNTED_API_KEY: "gnubok_sk_...",
            ACCOUNTED_URL: `${MCP}&client=claude-desktop`,
            ACCOUNTED_CLIENT: "claude-desktop",
          },
        },
      },
    });
  });

  it("installs the fortknox plugin and quotes the Claude Code URL", () => {
    expect(connectSnippet("claude-code", 0, API)).toBe(
      "/plugin marketplace add simonri/fortknox\n/plugin install fortknox@fortknox",
    );
    expect(connectSnippet("claude-code", 1, API)).toBe(
      `claude mcp add --transport http fortknox "${MCP}&client=claude-code"`,
    );
    expect(connectSnippet("claude-code", 2, API)).toBe(
      `claude mcp add --transport http fortknox \\\n  "${MCP}&client=claude-code" \\\n  --header "Authorization: Bearer gnubok_sk_..."`,
    );
  });

  it("falls back to the first mode and gives Cursor its url config", () => {
    expect(connectSnippet("other", 5, API)).toBe(`${MCP}&client=other`);
    expect(JSON.parse(connectSnippet("cursor", 0, API) ?? "")).toEqual({
      mcpServers: { fortknox: { url: `${MCP}&client=cursor` } },
    });
  });

  it("opens the client's own page where it has one", () => {
    expect(connectOpenHref("claude", API)).toBe(
      claudeConnectorLink({ origin: API, appName: "Fortknox" }),
    );
    expect(connectOpenHref("chatgpt", API)).toBe(
      "https://chatgpt.com/#settings/Connectors",
    );
    expect(connectOpenHref("grok", API)).toBe("https://grok.com/connectors");
    expect(connectOpenHref("gemini", API)).toBe("https://gemini.google.com/");
    expect(connectOpenHref("cursor", API)).toBeNull();
  });
});

describe("invoice email values (web copies)", () => {
  it("pins the default texts and placeholder keys to the mailer's (api.mailer.invoice_templates)", () => {
    expect(INVOICE_EMAIL_PLACEHOLDER_KEYS).toEqual([
      "fakturanummer",
      "kundnamn",
      "förnamn",
      "företag",
      "förfallodatum",
      "belopp",
    ]);
    expect(INVOICE_EMAIL_DEFAULT_TEXTS).toEqual({
      sv: {
        subject: "Faktura {fakturanummer} från {företag}",
        greeting: "Hej {förnamn},",
        body: "Tack för ditt förtroende! Bifogat hittar du din faktura.",
        signoff: "Med vänliga hälsningar,",
      },
      en: {
        subject: "Invoice {fakturanummer} from {företag}",
        greeting: "Hi {förnamn},",
        body: "Thank you for your business. Attached you will find your invoice.",
        signoff: "Kind regards,",
      },
    });
  });

  it("pins the recipient limit and parses the cc/bcc text", () => {
    expect(MAX_INVOICE_EMAIL_COPY_RECIPIENTS).toBe(19);
    expect(EMAIL_PATTERN.test("a@b.se")).toBe(true);
    expect(EMAIL_PATTERN.test("a@b")).toBe(false);
    expect(
      parseInvoiceRecipientText(" a@b.se\nA@B.se; c@d.se,,\n\ne@f.se "),
    ).toEqual(["a@b.se", "c@d.se", "e@f.se"]);
  });
});

describe("InvoiceEmailTextsSettings override diffing", () => {
  it("shows the standard text for a field without an override", () => {
    const display = buildDisplay({
      sv: { subject: "Egen rubrik", body: "  " },
    });
    expect(display.sv.subject).toBe("Egen rubrik");
    expect(display.sv.body).toBe(INVOICE_EMAIL_DEFAULT_TEXTS.sv.body);
    expect(display.en).toEqual(INVOICE_EMAIL_DEFAULT_TEXTS.en);
  });

  it("stores only the fields that differ from the standard, trimmed", () => {
    const display = buildDisplay(null);
    display.en.signoff = "  Cheers,  ";
    display.sv.greeting = INVOICE_EMAIL_DEFAULT_TEXTS.sv.greeting;
    expect(toOverrides(display)).toEqual({ en: { signoff: "Cheers," } });
  });

  it("reads all-defaults as null and snaps cleared fields back", () => {
    expect(toOverrides(buildDisplay(null))).toBeNull();
    const display = buildDisplay({ sv: { subject: "X" } });
    display.sv.subject = "   ";
    const normalized = normalize(display);
    expect(normalized.sv.subject).toBe(INVOICE_EMAIL_DEFAULT_TEXTS.sv.subject);
    expect(toOverrides(normalized)).toBeNull();
  });
});
