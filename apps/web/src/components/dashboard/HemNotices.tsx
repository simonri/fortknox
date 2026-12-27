"use client";

// Port of Accounted's src/components/dashboard/HemNotices.tsx.

import NoticeLines from "@/components/dashboard/NoticeLines";
import { signOutAndNavigate } from "@/lib/auth/session-client";
import type { Notice } from "@/lib/notices/types";
import { useAuth } from "@/providers/auth";

/**
 * Hem's notice line with the one action that needs client state: the
 * wrong-account hint signs the user out so they can come back in with their
 * other login (same flow as SandboxBanner). Rendered by the streamed notices
 * section, so the shell above it never waits for the notice detectors.
 */
export function HemNotices({ notices }: { notices: Notice[] }) {
  const { getAccessToken, logout } = useAuth();
  async function handleSwitchAccount() {
    await signOutAndNavigate(getAccessToken, logout, "/login");
  }

  return (
    <NoticeLines
      notices={notices}
      actionOverrides={{ other_account_hint: handleSwitchAccount }}
    />
  );
}
