/**
 * Oracle for purchasing.api.02's mail parsing (src/extensions/general/invoice-inbox/index.ts reads a forwarded
 * message/rfc822 attachment with mailparser's simpleParser):
 *
 * - parseEml: simpleParser over the eml (base64), reduced to what the webhook reads: from.text, the To text as the
 *   route builds innerTo, subject, messageId, date ("now" for the parse time), html when it is a string, text, and each attachment's metadata and
 *   content (base64).
 * - htmlToText: html-to-text's htmlToText with its defaults, as mailparser calls it.
 * Recorded by record_purchasing_api02.py; nothing here is Accounted code beyond what it imports.
 */

import { createRequire } from "node:module";
import { resolve } from "node:path";

// Bare packages resolve from the parity copy (the working directory run.mjs sets), not from this file.
const requireFromCopy = createRequire(resolve(process.cwd(), "package.json"));
const { simpleParser } = requireFromCopy(
  "mailparser",
) as typeof import("mailparser");
const { htmlToText: convert } = requireFromCopy("html-to-text") as {
  htmlToText: (html: string) => string;
};

export async function parseEml(emlBase64: string) {
  const parsed = await simpleParser(Buffer.from(emlBase64, "base64"));
  return {
    from: parsed.from?.text ?? null,
    to: Array.isArray(parsed.to)
      ? parsed.to.map((a) => a.text).join(", ")
      : (parsed.to?.text ?? null),
    subject: parsed.subject ?? null,
    messageId: parsed.messageId ?? null,
    // An invalid Date header is the parse time: recorded as "now" so the fixture stays deterministic.
    date: parsed.date
      ? Math.abs(parsed.date.getTime() - Date.now()) < 60_000
        ? "now"
        : parsed.date.toISOString()
      : null,
    html: typeof parsed.html === "string" ? parsed.html : null,
    text: parsed.text ?? null,
    attachments: (parsed.attachments || []).map((a) => ({
      contentType: a.contentType,
      contentDisposition: a.contentDisposition ?? null,
      contentId: a.contentId ?? null,
      size: a.size,
      filename: a.filename ?? null,
      content: a.content.toString("base64"),
    })),
  };
}

export function htmlToText(html: string) {
  return convert(html);
}
