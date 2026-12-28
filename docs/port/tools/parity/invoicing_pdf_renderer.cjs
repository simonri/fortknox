// The one @react-pdf/renderer instance of a recording: see invoicing_pdf_hooks.mjs. run.mjs runs in the Accounted copy.
const { createRequire } = require("node:module");

module.exports = createRequire(`${process.cwd()}/package.json`)(
  "@react-pdf/renderer",
);
