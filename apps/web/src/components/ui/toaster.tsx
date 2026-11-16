import { isValidElement, type ReactNode } from "react";
import { getErrorMessage } from "@/lib/errors/get-error-message";

/*
 * coerceToastNode of Accounted's src/components/ui/toaster.tsx, ported early by web_shell.web.02 for its test
 * (toaster-coerce.test.ts). The Toaster component itself, over Accounted's Radix toast and use-toast store, lands
 * in this file with web_shell.web.03; the root layout mounts sonner's Toaster until then.
 */

/**
 * The Toaster lives in the ROOT layout, as a sibling of {children}. A throw in
 * here escapes every segment error boundary and lands on global-error, which
 * blanks the entire app. Callers that hand over an unchecked `await
 * res.json()` field pass the canonical `{ code, message, … }` envelope object
 * rather than a string, and React throws "Objects are not valid as a React
 * child" on it.
 *
 * Individual call sites are still expected to run their errors through
 * getErrorMessage. This is the choke point that keeps the one that forgets
 * from taking the whole app down with it.
 */
export function coerceToastNode(value: ReactNode): ReactNode {
  if (value == null || typeof value === "string" || typeof value === "number")
    return value;
  if (typeof value === "boolean") return null;
  if (isValidElement(value)) return value;
  // Arrays are legitimate React children, but an unchecked JSON array can hold
  // objects, and one of those still throws. Coerce members too; elements pass
  // through by identity so their keys survive.
  if (Array.isArray(value)) return value.map(coerceToastNode);
  return getErrorMessage(value);
}
