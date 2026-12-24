// Module hooks for recording the invoice PDF (record_invoicing_pdf.py passes this file with node's --import).
//
// react-pdf 4.5 needs the client build of React, so the recording cannot run under `--conditions react-server`; and
// under tsx the static imports of @react-pdf/renderer (the fonts) and render-invoice-pdf.ts's dynamic one get two
// instances with a font store each. So `server-only` resolves to its empty build here, and every
// @react-pdf/renderer import to the one instance `require` loads.

import { registerHooks } from "node:module";

const RENDERER = "@react-pdf/renderer";
const SINGLE = new URL("./invoicing_pdf_renderer.cjs", import.meta.url).href;

registerHooks({
  resolve(specifier, context, next) {
    if (specifier === "server-only") {
      return next(specifier, {
        ...context,
        conditions: [...context.conditions, "react-server"],
      });
    }
    if (specifier === RENDERER && !context.conditions.includes("require"))
      return { url: SINGLE, shortCircuit: true };
    return next(specifier, context);
  },
});
