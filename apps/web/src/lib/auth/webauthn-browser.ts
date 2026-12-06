import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/auth/webauthn-browser.ts (auth.web.03), the browser half of a security-key ceremony
 * (crm#1448), added by tenancy.delta.04 for SecurityKeySettings. The support check is copied as the pin spells it;
 * the ceremony throws PortStub until auth ports the codec. Row: docs/port/manifest/stubs/tenancy.csv.
 */

type JsonOptions = Record<string, unknown>;
type JsonCredential = {
  id: string;
  rawId: string;
  type: "public-key";
  response: Record<string, unknown>;
} & Record<string, unknown>;

export function browserSupportsWebauthn(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof window.PublicKeyCredential !== "undefined" &&
    typeof navigator?.credentials?.create === "function"
  );
}

/** Register a new key. Null when the user cancelled or the browser refused. */
export async function createWebauthnCredential(
  _publicKey: JsonOptions,
): Promise<JsonCredential | null> {
  throw new PortStub(
    "src/lib/auth/webauthn-browser.ts:createWebauthnCredential",
  );
}
