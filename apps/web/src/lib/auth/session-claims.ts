/**
 * The session facts Accounted's auth pages read off the Supabase client (`auth.getUser()`'s app_metadata,
 * `mfa.getAuthenticatorAssuranceLevel()`, `mfa.listFactors()`), read here from the Auth0 access token the API
 * verifies. The post-login Action puts them in namespaced claims (DECISIONS 2026-11-15 auth.api.01;
 * api.auth.dependencies.user_info_from_claims reads the same names): `app_metadata`, `amr` ("mfa" in it is the AAL2
 * session) and `has_verified_factor`.
 *
 * The browser only decodes the payload, it does not verify the signature: these facts steer which screen a page
 * shows, exactly as the Supabase client's local session did, and every write is re-checked by the API.
 */

import { useEffect, useState } from "react";
import { useAuth } from "@/providers/auth";

const DEFAULT_NAMESPACE = "https://fortknox.example/";

export interface SessionClaims {
  app_metadata: Record<string, unknown>;
  /** 'aal2' when the session passed MFA, else 'aal1'. */
  currentLevel: "aal1" | "aal2";
  /** Whether the account has a verified factor; null when the token does not say. */
  hasVerifiedFactor: boolean | null;
}

export function claimsNamespace(): string {
  return import.meta.env.FORTKNOX_AUTH0_CLAIMS_NAMESPACE || DEFAULT_NAMESPACE;
}

function decodePayload(token: string): Record<string, unknown> | null {
  const parts = token.split(".");
  if (parts.length !== 3) return null;
  try {
    const base64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    const padded = base64 + "=".repeat((4 - (base64.length % 4)) % 4);
    const bytes = Uint8Array.from(atob(padded), (c) => c.charCodeAt(0));
    const payload: unknown = JSON.parse(new TextDecoder().decode(bytes));
    return payload && typeof payload === "object" && !Array.isArray(payload)
      ? (payload as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

/**
 * The claims of an access token, or null when it is not a JWT (a dev-mode `dev:<email>` bearer, or no token): the
 * pages then skip the checks that need them, as a Supabase page did when getUser() returned no user.
 */
export function decodeSessionClaims(
  token: string | null | undefined,
  namespace: string = claimsNamespace(),
): SessionClaims | null {
  if (!token) return null;
  const payload = decodePayload(token);
  if (!payload) return null;
  const claim = (name: string): unknown =>
    `${namespace}${name}` in payload
      ? payload[`${namespace}${name}`]
      : payload[name];
  const meta = claim("app_metadata");
  const amr = claim("amr");
  const factor = claim("has_verified_factor");
  return {
    app_metadata:
      meta && typeof meta === "object" && !Array.isArray(meta)
        ? (meta as Record<string, unknown>)
        : {},
    currentLevel: Array.isArray(amr) && amr.includes("mfa") ? "aal2" : "aal1",
    hasVerifiedFactor: typeof factor === "boolean" ? factor : null,
  };
}

/** Supabase's assurance levels from the claims: the next level is aal2 once a verified factor exists. */
export function assuranceLevel(claims: SessionClaims): {
  currentLevel: string;
  nextLevel: string;
} {
  return {
    currentLevel: claims.currentLevel,
    nextLevel: claims.hasVerifiedFactor ? "aal2" : claims.currentLevel,
  };
}

/** The signed-in session's claims: `undefined` while loading, null without a decodable token. */
export async function readSessionClaims(
  getAccessToken: () => Promise<string | undefined>,
): Promise<SessionClaims | null> {
  try {
    return decodeSessionClaims(await getAccessToken());
  } catch {
    return null;
  }
}

export function useSessionClaims(): SessionClaims | null | undefined {
  const { isLoading, isAuthenticated, getAccessToken } = useAuth();
  const [claims, setClaims] = useState<SessionClaims | null | undefined>(
    undefined,
  );
  useEffect(() => {
    if (isLoading) return;
    if (!isAuthenticated) {
      setClaims(null);
      return;
    }
    let cancelled = false;
    void readSessionClaims(getAccessToken).then((value) => {
      if (!cancelled) setClaims(value);
    });
    return () => {
      cancelled = true;
    };
  }, [isLoading, isAuthenticated, getAccessToken]);
  return claims;
}
