import { Button } from "@fortknox/ui/components/button";
import { createFileRoute } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslations } from "use-intl";
import { AuthPageSkeleton } from "@/components/auth/AuthPageSkeleton";
import { finishCallback } from "@/lib/auth/auth-callback";
import { useSearchParams } from "@/lib/navigation/use-search-params";
import { useAuth } from "@/providers/auth";

/*
 * The click an emailed auth link waits for (port of src/app/(auth)/auth/confirm/page.tsx and confirm-link-form.tsx,
 * ported early by auth.delta.01; lib/auth/confirm-link.ts). The /auth/callback page held the link's one-time token
 * and sent the browser here; the button continues the callback with it. Mail scanners fetch this page but never press
 * the button, so the token survives them. Laid out like the other auth pages (StandalonePage waits on
 * web_shell.web.06).
 */

export const Route = createFileRoute("/auth/confirm")({
  component: ConfirmLinkPage,
  pendingComponent: AuthPageSkeleton,
});

type LinkKind = "recovery" | "signup" | "invite" | "email_change" | "other";

/**
 * The page repeats what the mail asked for. A magic link reaches a mailbox only as the BankID signup confirmation:
 * no flow here mails a magic-link sign-in. So it shares the signup copy, as does GoTrue's generic email type.
 */
function linkKind(type: string | null): LinkKind {
  switch (type) {
    case "recovery":
    case "invite":
    case "email_change":
      return type;
    case "signup":
    case "magiclink":
    case "email":
      return "signup";
    default:
      return "other";
  }
}

function ConfirmLinkPage() {
  const query = useSearchParams();
  const t = useTranslations("auth_confirm");
  const { isLoading, isAuthenticated, getAccessToken, logout } = useAuth();
  // The script's one job beyond the click: stop a second one, which would find the token already taken.
  const [busy, setBusy] = useState(false);

  const kind = linkKind(query.get("type"));
  const copy = {
    title: t(`${kind}_title`),
    subtitle: t(`${kind}_subtitle`),
    button: t(`${kind}_button`),
  };

  const confirm = () => {
    if (busy || isLoading) return;
    setBusy(true);
    void finishCallback(new URLSearchParams(window.location.search), {
      confirmClick: true,
      getAccessToken: isAuthenticated ? getAccessToken : null,
      endSession: (returnTo) => logout({ returnTo }),
    });
  };

  return (
    <div className="min-h-dvh flex flex-col items-center justify-center bg-background p-4">
      <div className="w-full max-w-sm animate-slide-up text-center">
        <h1 className="font-display text-3xl tracking-tight">{copy.title}</h1>
        <p className="text-muted-foreground text-sm mt-2">{copy.subtitle}</p>
        <div className="mt-8 flex flex-col gap-3">
          <Button
            type="button"
            size="lg"
            className="w-full"
            onClick={confirm}
            disabled={busy || isLoading}
          >
            {busy ? t("verifying") : copy.button}
          </Button>
          <p className="text-xs text-muted-foreground">{t("hint")}</p>
        </div>
      </div>
    </div>
  );
}
