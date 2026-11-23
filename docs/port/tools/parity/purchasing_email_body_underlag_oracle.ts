/**
 * Oracle for purchasing.web.04's email-body-underlag.tsx (ported early by purchasing.api.02):
 *
 * - buildModel: buildEmailBodyUnderlagModel, with each original's bytes as base64.
 * - emailBodyToText / isSubstantiveBody: the exports as they are.
 * - renderPdf: renderEmailBodyUnderlag's PDF as base64; record_purchasing_web04.py extracts its text with pypdfium2.
 * Recorded by record_purchasing_web04.py; nothing here is Accounted code beyond what it imports.
 */

import {
  buildEmailBodyUnderlagModel,
  type EmailBodyUnderlagInput,
  emailBodyToText as emailBodyToTextTs,
  isSubstantiveBody as isSubstantiveBodyTs,
  renderEmailBodyUnderlag,
} from "@/extensions/general/invoice-inbox/lib/email-body-underlag";

export function buildModel(
  input: EmailBodyUnderlagInput,
  opts: { requireSubstantive?: boolean },
) {
  const model = buildEmailBodyUnderlagModel(input, opts);
  if (!model) return null;
  return {
    ...model,
    originals: model.originals.map((o) => ({
      name: o.name,
      mimeType: o.mimeType,
      bytes: Buffer.from(o.bytes).toString("base64"),
    })),
  };
}

export function emailBodyToText(html: string | null, text: string | null) {
  return emailBodyToTextTs(html, text);
}

export function isSubstantiveBody(text: string) {
  return isSubstantiveBodyTs(text);
}

export async function renderPdf(
  input: EmailBodyUnderlagInput,
  opts: { requireSubstantive?: boolean; generatedAt?: string },
) {
  const out = await renderEmailBodyUnderlag(input, opts);
  if (!out) return null;
  return { name: out.name, pdf: Buffer.from(out.buffer).toString("base64") };
}
