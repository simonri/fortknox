/**
 * Oracle for the owner values events.delta.01 copied as typed stubs (ruling 1): the invoicing-only role of
 * src/lib/auth/invoicer-role.ts (INVOICER_ROLE, INVOICER_API_SCOPES) and roleAllowsScope over every role and scope the
 * events feed can meet. Recorded by record_events_delta01.py; nothing here is Accounted code beyond what it imports.
 */

import {
  INVOICER_API_SCOPES,
  INVOICER_ROLE,
  roleAllowsScope,
} from "@/lib/auth/invoicer-role";

export function invoicerRoleValues(): unknown {
  return { INVOICER_ROLE, INVOICER_API_SCOPES: [...INVOICER_API_SCOPES] };
}

export function roleAllowsScopeCase(
  role: string | null,
  scope: string | null,
): unknown {
  return roleAllowsScope(
    role,
    (scope ?? undefined) as Parameters<typeof roleAllowsScope>[1],
  );
}
