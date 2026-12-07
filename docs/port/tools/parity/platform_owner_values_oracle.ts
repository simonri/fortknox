// The owner values platform.delta.04 copied into their owners' packages (RULINGS 1) for the invitation and invoice
// mails, read at the pin so the Python copies are pinned to them (record_platform_owner_values.py).
import { INVITE_TTL_HOURS, INVITE_TTL_SECONDS } from "@/lib/auth/invite-ttl";
import { INVOICE_AUTOGIRO_TEXT } from "@/lib/invoices/payment-rows";

export function ownerValues(): unknown {
  return { INVITE_TTL_HOURS, INVITE_TTL_SECONDS, INVOICE_AUTOGIRO_TEXT };
}
