/** Every text of a react-pdf element tree, page by page: the file's own text is hyphenated English-style where a line wraps. */

function ownText(node: any): string {
  if (Array.isArray(node)) return node.map(ownText).join("");
  return typeof node === "string" || typeof node === "number"
    ? String(node)
    : "";
}

function walk(node: any, out: string[][]): void {
  if (Array.isArray(node)) {
    for (const child of node) walk(child, out);
    return;
  }
  if (typeof node !== "object" || node === null) return;
  if (typeof node.type === "function") {
    walk(node.type(node.props), out);
    return;
  }
  if (node.type === "PAGE") out.push([]);
  if (node.type === "TEXT") {
    const own = ownText(node.props.children);
    if (own) out.at(-1)!.push(own);
    return;
  }
  walk(node.props.children, out);
}

export function pages(element: any): string[][] {
  const out: string[][] = [];
  walk(element, out);
  return out;
}
