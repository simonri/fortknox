"""src/lib/invoices/invoice-attachment-limits.ts, the server's constants (ported early by invoicing.delta.03). The per-file
limit, the picked-file checks and which send step offers the files are the browser's alone:
apps/web/src/lib/invoices/invoice-attachment-limits.ts."""

from typing import Final

# At most this many files ride along with one invoice.
MAX_INVOICE_ATTACHMENTS: Final = 10
# "Emails can be no larger than 40MB (including attachments after Base64 encoding)" (Resend). Base64 turns 3 bytes into
# 4, so 25 MB of files is 33.4 MB on the wire, which leaves room for the PDF, body and headers.
MAX_INVOICE_ATTACHMENTS_TOTAL_BYTES: Final = 25 * 1024 * 1024
# Peppol carries the files inside the e-faktura itself, base64-encoded. PDF only: the format every receiving system can
# show.
PEPPOL_ATTACHMENT_MIME_TYPE: Final = "application/pdf"
# At most this much file data inside one e-faktura: many access points refuse messages over 10 MB, and base64 turns 5 MB
# into 6.7 MB, which leaves room for the invoice XML.
MAX_PEPPOL_ATTACHMENTS_TOTAL_BYTES: Final = 5 * 1024 * 1024
