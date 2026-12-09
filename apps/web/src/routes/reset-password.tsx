import { Button } from "@fortknox/ui/components/button";
import { Input } from "@fortknox/ui/components/input";
import { Label } from "@fortknox/ui/components/label";
import { Skeleton } from "@fortknox/ui/components/skeleton";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { createFileRoute, useRouter } from "@tanstack/react-router";
import { KeyRound } from "lucide-react";
import { useEffect, useState } from "react";
import { useLocale, useTranslations } from "use-intl";
import { AuthFormError } from "@/components/auth/AuthFormError";
import { AuthPageSkeleton } from "@/components/auth/AuthPageSkeleton";
import { apiUrl } from "@/lib/api-base-url";
import { auth0TicketUrl, bearerHeaders } from "@/lib/auth/auth-callback";
import { INVITE_PROBLEM_MESSAGE_KEYS } from "@/lib/auth/consume-invite-cookie";
import { handoffPendingInvite } from "@/lib/auth/invite-handoff";
import { passwordSavedDespiteFailure } from "@/lib/auth/password-change-result";
import { assuranceLevel, readSessionClaims } from "@/lib/auth/session-claims";
import { signOutEverywhereAndLeave } from "@/lib/auth/session-client";
import { refreshAccessToken } from "@/lib/auth-token";
import {
  type ErrorLocale,
  getErrorMessage,
} from "@/lib/errors/get-error-message";
import { useSearchParams } from "@/lib/navigation/use-search-params";
import { useAuth } from "@/providers/auth";

/*
 * Accounted's src/app/(auth)/reset-password/page.tsx. (auth)/loading.tsx is the route's pendingComponent.
 *
 * Accounted had three entry modes. Under Auth0 the recovery itself (the link's one-time token, the typed code) is
 * Auth0's password-change ticket page, which the mail link reaches through /auth/callback, so two remain
 * (DECISIONS 2026-11-16 auth.web.01):
 *
 * - 'set-password': a session exists (the callback sends a signed-in recovery or admin invite here).
 * - 'confirm-link': no session, the link points here with ?token_hash=. The ticket is opened ONLY on an explicit
 *   button click: corporate mail scanners (Microsoft Defender SafeLinks) render pages and follow links but do not
 *   click buttons, so the one-time ticket survives scanning.
 *
 * Without either, the visitor is sent to /login, where the reset is requested (Accounted's 'enter-code' typed the
 * code GoTrue mailed; Auth0 mails a link only).
 *
 * A failed step says so in the form, never in a toast. The restyle onto StandalonePage waits on web_shell.web.06.
 */
type Mode = "loading" | "set-password" | "confirm-link";

export const Route = createFileRoute("/reset-password")({
  component: ResetPasswordPage,
  pendingComponent: AuthPageSkeleton,
});

function ResetPasswordPage() {
  const t = useTranslations("reset_password");
  const tInvite = useTranslations("invite");
  const tCommon = useTranslations("common");
  const errorLocale = useLocale() as ErrorLocale;
  // A failed step says so in the form, under the heading, never in a toast that leaves the page looking untouched.
  const [formError, setFormError] = useState<string | null>(null);
  // The password IS saved, but the auth server did not confirm that the other devices were signed out (POST
  // /account/password answers that as an error). The form is gone then: the same password sent again is refused as
  // unchanged. In its place is the way out the message names.
  const [savedUnconfirmed, setSavedUnconfirmed] = useState(false);
  const searchParams = useSearchParams();
  const tokenHash = searchParams.get("token_hash");
  const [mode, setMode] = useState<Mode>("loading");
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [isLoading, setIsLoading] = useState(false);
  const { toast } = useToast();
  const router = useRouter();
  const auth = useAuth();

  useEffect(() => {
    if (auth.isLoading || mode !== "loading") return;
    if (auth.isAuthenticated) setMode("set-password");
    else if (tokenHash) setMode("confirm-link");
    else router.history.replace("/login");
  }, [auth.isLoading, auth.isAuthenticated, tokenHash, mode, router]);

  const handleConfirmLink = () => {
    if (!tokenHash) return;
    setIsLoading(true);
    const ticketUrl = auth0TicketUrl("recovery", tokenHash);
    if (ticketUrl) {
      window.location.assign(ticketUrl);
      return;
    }
    setIsLoading(false);
    setFormError(t("link_invalid_description"));
  };

  const handleResetPassword = async (e: React.FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    setIsLoading(true);
    setFormError(null);

    const strong =
      password.length >= 8 &&
      /[a-z]/.test(password) &&
      /[A-Z]/.test(password) &&
      /[0-9]/.test(password) &&
      /[^a-zA-Z0-9]/.test(password);

    if (!strong) {
      setFormError(t("weak_description"));
      setIsLoading(false);
      return;
    }

    if (password !== confirmPassword) {
      setFormError(`${t("mismatch_title")}. ${t("mismatch_description")}`);
      setIsLoading(false);
      return;
    }

    try {
      // Routed through the API so the has_password flag flips in lock-step
      // with the password update. This is the unlock path for BankID-only
      // users who enrolled MFA and got locked out: the API flips
      // has_password, and the lockout banner disappears the next time they
      // log in.
      const res = await fetch(apiUrl("/account/password"), {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          ...(await bearerHeaders(auth.getAccessToken)),
        },
        body: JSON.stringify({ password }),
      });

      if (!res.ok) {
        const body = (await res.json().catch(() => ({}))) as {
          error?: unknown;
        };
        // Head's `fallback` option (platform.delta.05): the page's sentence
        // in place of the generic one.
        const message = getErrorMessage(body, { locale: errorLocale });
        setFormError(
          message === getErrorMessage(null, { locale: errorLocale })
            ? `${t("save_failed_title")}. ${t("save_failed_description")}`
            : message,
        );
        if (passwordSavedDespiteFailure(body)) setSavedUnconfirmed(true);
        return;
      }

      // A fresh token carries the flipped has_password (the claims are the
      // login-time copy), which the handoff below and later pages read.
      await refreshAccessToken();

      toast({
        title: t("saved_title"),
        description: t("saved_description"),
      });

      // Only now, with the reset finished and the session proven by the 2xx
      // above (that route runs requireAuth()), pick up a pending invitation.
      // This is the recovery flow's copy of what login, register and
      // /mfa/verify already do, and it is the only chance an invitee who
      // already has a company of their own gets: the server-side retry on
      // the onboarding page never sees them. See lib/auth/invite-handoff.ts.
      const inviteDestination = await handoffPendingInvite({
        getUser: async () => readSessionClaims(auth.getAccessToken),
        getAssuranceLevel: async () => {
          const claims = await readSessionClaims(auth.getAccessToken);
          return claims ? assuranceLevel(claims) : null;
        },
        reportProblem: (problem) => {
          const keys = INVITE_PROBLEM_MESSAGE_KEYS[problem];
          toast({
            title: tInvite(keys.title),
            description: tInvite(keys.body),
            variant: "destructive",
          });
        },
      });

      if (inviteDestination) {
        // Hard navigation: either the membership and the active company just
        // changed server-side, or the destination re-runs acceptance on the
        // server. Both leave the client router's cached render stale.
        window.location.href = inviteDestination;
        return;
      }

      router.history.push("/");
    } catch {
      setFormError(
        `${t("save_failed_title")}. ${t("save_failed_description")}`,
      );
    } finally {
      setIsLoading(false);
    }
  };

  const handleSignOutEverywhere = async () => {
    setIsLoading(true);
    await signOutEverywhereAndLeave(auth.getAccessToken, auth.logout);
  };

  const subtitle =
    mode === "confirm-link" ? t("confirm_subtitle") : t("subtitle");

  return (
    <div className="min-h-dvh flex flex-col items-center justify-center bg-frame p-4">
      <div className="w-full max-w-sm animate-slide-up">
        <div className="text-center mb-10">
          <div className="flex justify-center mb-4">
            <div className="h-14 w-14 rounded-xl bg-primary/8 flex items-center justify-center">
              <KeyRound className="h-7 w-7 text-primary" />
            </div>
          </div>
          <h1 className="text-2xl tracking-tight">{t("title")}</h1>
          <p className="text-muted-foreground text-sm mt-2">{subtitle}</p>
        </div>

        <div className="rounded-lg border bg-card p-6 space-y-4">
          {formError && <AuthFormError message={formError} />}
          {mode === "loading" && (
            <div className="space-y-4">
              <Skeleton className="h-4 w-1/3" />
              <Skeleton className="h-11 w-full" />
              <Skeleton className="h-11 w-full" />
            </div>
          )}

          {mode === "confirm-link" && (
            <div className="space-y-5">
              <Button
                type="button"
                size="lg"
                className="w-full"
                onClick={handleConfirmLink}
                loading={isLoading}
              >
                {isLoading ? t("confirm_verifying") : t("confirm_button")}
              </Button>
              <p className="text-xs text-muted-foreground text-center">
                {t("confirm_hint")}
              </p>
            </div>
          )}

          {mode === "set-password" && savedUnconfirmed && (
            <Button
              type="button"
              size="lg"
              className="w-full"
              onClick={handleSignOutEverywhere}
              loading={isLoading}
            >
              {tCommon("logout_everywhere")}
            </Button>
          )}

          {mode === "set-password" && !savedUnconfirmed && (
            <form onSubmit={handleResetPassword} className="space-y-5">
              <div className="space-y-2">
                <Label htmlFor="password">{t("new_password_label")}</Label>
                <Input
                  id="password"
                  type="password"
                  autoComplete="new-password"
                  placeholder={t("new_password_placeholder")}
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  required
                  minLength={8}
                  disabled={isLoading}
                  className="h-11"
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="confirm_password">
                  {t("confirm_password_label")}
                </Label>
                <Input
                  id="confirm_password"
                  type="password"
                  autoComplete="new-password"
                  placeholder={t("confirm_password_placeholder")}
                  value={confirmPassword}
                  onChange={(e) => setConfirmPassword(e.target.value)}
                  required
                  minLength={8}
                  disabled={isLoading}
                  className="h-11"
                />
              </div>
              <Button
                type="submit"
                size="lg"
                className="w-full"
                loading={isLoading}
              >
                {isLoading ? t("submitting") : t("submit")}
              </Button>
            </form>
          )}
        </div>
      </div>
    </div>
  );
}
