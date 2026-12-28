/**
 * Oracle for src/lib/collections/payment-record.tsx (ported early by invoicing.api.17): the file name, the rows and the
 * PDF as base64, whose text record_invoicing_collections_payment_record.py extracts with pypdfium2.
 */

import { createRequire } from "node:module";
import { join } from "node:path";
import {
  buildPaymentRecordModel,
  type PaymentRecordInput,
  PaymentRecordPDF,
  paymentRecordFilename,
  paymentRecordRows,
} from "@/lib/collections/payment-record";

// The renderer instance the template imports: the one in Accounted's node_modules, not beside this file.
const { renderToBuffer } = createRequire(join(process.cwd(), "package.json"))(
  "@react-pdf/renderer",
);

type Input = Omit<PaymentRecordInput, "bookedAt"> & { bookedAt: string };

const model = (input: Input) =>
  buildPaymentRecordModel({ ...input, bookedAt: new Date(input.bookedAt) });

export const record = (input: Input) => ({
  filename: paymentRecordFilename(model(input)),
  rows: paymentRecordRows(model(input)).map((r) => [r.label, r.value]),
});

export const renderPdf = async (input: Input) =>
  Buffer.from(
    await renderToBuffer(PaymentRecordPDF({ model: model(input) })),
  ).toString("base64");
