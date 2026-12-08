import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/auth/invoicer-role.ts (auth.api.04): the invoicing-only role's gates, read by the
 * dashboard shell, the menu's gates and the command palette (web_shell.delta.01) on every page, so they answer
 * neutrally until auth ports them: no role is the invoicer, every page opens, nothing redirects.
 */
export function isInvoicerRole(_role: string | null | undefined): boolean {
  markPortStub("src/lib/auth/invoicer-role.ts:isInvoicerRole");
  return false;
}

export function isInvoicerPagePath(_pathname: string): boolean {
  markPortStub("src/lib/auth/invoicer-role.ts:isInvoicerPagePath");
  return true;
}

export function invoicerPageRedirect(
  _role: string | null | undefined,
  _pathname: string,
): string | null {
  markPortStub("src/lib/auth/invoicer-role.ts:invoicerPageRedirect");
  return null;
}
