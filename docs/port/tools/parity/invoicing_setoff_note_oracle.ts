/**
 * Oracle for src/lib/invoices/counterparty-setoff (invoicing.api.22): the set-off id, and the kvittningsavräkning's file
 * name and PDF as base64, whose text record_invoicing_setoff_note.py extracts with pypdfium2.
 */

import { createRequire } from "node:module";
import { join } from "node:path";
import { setoffId } from "@/lib/invoices/counterparty-setoff/ids";
import {
  type SetoffNoteInput,
  SetoffNotePDF,
  setoffNoteFilename,
} from "@/lib/invoices/counterparty-setoff/note-pdf";

// The renderer instance the template imports: the one in Accounted's node_modules, not beside this file.
const { renderToBuffer } = createRequire(join(process.cwd(), "package.json"))(
  "@react-pdf/renderer",
);

export { setoffId, setoffNoteFilename };

export const renderPdf = async (input: SetoffNoteInput) =>
  Buffer.from(await renderToBuffer(SetoffNotePDF({ input }))).toString(
    "base64",
  );
