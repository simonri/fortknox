/**
 * Oracle for the årsredovisning PDFs of closing.api.01 (part 2): ArsredovisningPDF and ArsredovisningK3PDF
 * (src/lib/bokslut/arsredovisning/arsredovisning-pdf.tsx, arsredovisning-k3-pdf.tsx) over one {data, mode} case.
 *
 * Returns what the element tree prints, page element by page element: the running header, the footer label, whether the
 * draft watermark is on it and every <Text> in document order; and the page count of the rendered file. The tree is read
 * rather than the file's text because react-pdf hyphenates English-style where a line wraps. Recorded by
 * record_closing_api01_pdf.py.
 */

import { createRequire } from "node:module";
import { join } from "node:path";
import { ArsredovisningK3PDF } from "@/lib/bokslut/arsredovisning/arsredovisning-k3-pdf";
import { ArsredovisningPDF } from "@/lib/bokslut/arsredovisning/arsredovisning-pdf";

// A package, not an "@/" path: resolved from the Accounted copy the recorder runs in.
const { renderToBuffer } = createRequire(join(process.cwd(), "package.json"))(
  "@react-pdf/renderer",
) as typeof import("@react-pdf/renderer");

interface Element {
  type: unknown;
  props: { children?: unknown; fixed?: boolean };
}

interface PrintedPage {
  header: string[];
  label: string;
  watermark: boolean;
  texts: string[];
}

const isElement = (node: unknown): node is Element =>
  typeof node === "object" &&
  node !== null &&
  "type" in node &&
  "props" in node;

function ownText(node: unknown): string {
  if (Array.isArray(node)) return node.map(ownText).join("");
  return typeof node === "string" || typeof node === "number"
    ? String(node)
    : "";
}

function walk(
  node: unknown,
  parent: PrintedPage | null,
  pages: PrintedPage[],
  fixed: boolean,
): void {
  let page = parent;
  if (Array.isArray(node)) {
    for (const child of node) walk(child, page, pages, fixed);
    return;
  }
  if (!isElement(node)) return;
  if (typeof node.type === "function") {
    walk(
      (node.type as (props: unknown) => unknown)(node.props),
      page,
      pages,
      fixed,
    );
    return;
  }
  if (node.type === "PAGE") {
    page = { header: [], label: "", watermark: false, texts: [] };
    pages.push(page);
  }
  if (node.type === "TEXT") {
    const text = ownText(node.props.children);
    if (!page) throw new Error("text outside a page");
    if (node.props.fixed) {
      if (text === "GRANSKNINGSUTKAST") page.watermark = true;
      else page.label = text;
    } else if (fixed) page.header.push(text);
    else page.texts.push(text);
    return;
  }
  walk(node.props.children, page, pages, fixed || node.props.fixed === true);
}

type Props = Parameters<typeof ArsredovisningPDF>[0];

export async function arsredovisningPdf(props: Props): Promise<unknown> {
  const element =
    props.data.accounting_framework === "k3"
      ? ArsredovisningK3PDF(props)
      : ArsredovisningPDF(props);
  const pages: PrintedPage[] = [];
  walk(element, null, pages, false);
  const file = (await renderToBuffer(element)).toString("latin1");
  return { pages, pageCount: (file.match(/\/Type \/Page\b/g) ?? []).length };
}
