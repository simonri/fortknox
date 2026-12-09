import { Button } from "@fortknox/ui/components/button";
import { Input } from "@fortknox/ui/components/input";
import { Label } from "@fortknox/ui/components/label";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { createFileRoute, useRouter } from "@tanstack/react-router";
import { KeyRound } from "lucide-react";
import { useEffect, useState } from "react";
import { useTranslations } from "use-intl";
import { AuthFormError } from "@/components/auth/AuthFormError";
import { AuthPageSkeleton } from "@/components/auth/AuthPageSkeleton";
import { apiUrl } from "@/lib/api-base-url";
import { bearerHeaders } from "@/lib/auth/auth-callback";
import { userHasPassword } from "@/lib/auth/has-password";
import { passwordSavedDespiteFailure } from "@/lib/auth/password-change-result";
import { safeReturnTo } from "@/lib/auth/safe-return-to";
import { readSessionClaims } from "@/lib/auth/session-claims";
import { signOutEverywhereAndLeave } from "@/lib/auth/session-client";
import { refreshAccessToken } from "@/lib/auth-token";
import { getErrorMessage } from "@/lib/errors/get-error-message";
import { useSearchParams } from "@/lib/navigation/use-search-params";
import { useAuth } from "@/providers/auth";

/*
 * Accounted's src/app/(auth)/account/set-password/page.tsx; (auth)/loading.tsx is the route's pendingComponent. The
 * user's app_metadata is read from the access token's claims (lib/auth/session-claims.ts) where Accounted called
 * getUser(); the password is written by POST /account/password, as in Accounted. A failed save says so in the form,
 * not in a toast; the restyle onto StandalonePage waits on web_shell.web.06.
 */

export const Route = createFileRoute("/account/set-password")({
  component: SetPasswordContent,
  pendingComponent: AuthPageSkeleton,
});

function SetPasswordContent() {
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [isLoading, setIsLoading] = useState(false);
  // A failed save says so in the form, not in a toast.
  const [formError, setFormError] = useState<string | null>(null);
  // The password IS saved, but the auth server did not confirm that the other devices were signed out (POST
  // /account/password answers that as an error). The form is gone then: the same password sent again is refused as
  // unchanged. In its place is the way out the message names.
  const [savedUnconfirmed, setSavedUnconfirmed] = useState(false);
  const tCommon = useTranslations("common");
  const { toast } = useToast();
  const router = useRouter();
  const searchParams = useSearchParams();
  const auth = useAuth();

  const returnTo = safeReturnTo(
    searchParams.get("returnTo"),
    "/settings/account",
  );

  // Users who already have a password don't belong here: bounce them away.
  useEffect(() => {
    if (auth.isLoading) return;
    let cancelled = false;
    (async () => {
      if (!auth.isAuthenticated) {
        router.history.replace("/login");
        return;
      }
      const claims = await readSessionClaims(auth.getAccessToken);
      if (cancelled || !claims) return;
      if (userHasPassword(claims)) {
        router.history.replace(returnTo);
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [auth.isLoading, auth.isAuthenticated]);

  const handleSetPassword = async (e: React.FormEvent<HTMLFormElement>) => {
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
      setFormError(
        "Lösenordet måste vara minst 8 tecken och innehålla versaler, gemener, siffror och specialtecken.",
      );
      setIsLoading(false);
      return;
    }

    if (password !== confirmPassword) {
      setFormError(
        "Lösenorden matchar inte. Kontrollera att du skrev samma lösenord i båda fälten.",
      );
      setIsLoading(false);
      return;
    }

    try {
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
        const message = getErrorMessage(body);
        setFormError(
          message === getErrorMessage(null)
            ? "Kunde inte spara lösenord. Försök igen senare."
            : message,
        );
        if (passwordSavedDespiteFailure(body)) setSavedUnconfirmed(true);
        return;
      }

      // The token's app_metadata is the login-time copy: a fresh token carries
      // has_password, as getUser() was fresh in Accounted (the MFA enrolment
      // this usually returns to would bounce back here on the stale flag).
      await refreshAccessToken();

      toast({
        title: "Lösenord sparat",
        description: "Du kan nu aktivera tvåfaktorsautentisering.",
      });

      router.history.push(returnTo);
    } catch {
      setFormError("Något gick fel. Försök igen senare.");
    } finally {
      setIsLoading(false);
    }
  };

  const handleSignOutEverywhere = async () => {
    setIsLoading(true);
    await signOutEverywhereAndLeave(auth.getAccessToken, auth.logout);
  };

  return (
    <div className="min-h-dvh flex flex-col items-center justify-center bg-background p-4">
      <div className="w-full max-w-sm animate-slide-up">
        <div className="text-center mb-10">
          <div className="flex justify-center mb-4">
            <div className="h-14 w-14 rounded-lg bg-secondary flex items-center justify-center">
              <KeyRound className="h-7 w-7 text-primary" />
            </div>
          </div>
          <h1 className="font-display text-3xl tracking-tight">
            Sätt ett lösenord
          </h1>
          <p className="text-muted-foreground text-sm mt-2">
            Du loggade in med BankID. För att aktivera tvåfaktorsautentisering
            eller logga in med e-post behöver du först sätta ett lösenord.
          </p>
        </div>

        <div className="rounded-lg border border-border bg-card p-6 space-y-4">
          {formError && <AuthFormError message={formError} />}
          {savedUnconfirmed ? (
            <Button
              type="button"
              size="lg"
              className="w-full"
              onClick={handleSignOutEverywhere}
              loading={isLoading}
            >
              {tCommon("logout_everywhere")}
            </Button>
          ) : (
            <form onSubmit={handleSetPassword} className="space-y-4">
              <div className="space-y-2">
                <Label htmlFor="password">Lösenord</Label>
                <Input
                  id="password"
                  type="password"
                  autoComplete="new-password"
                  placeholder="Minst 8 tecken, Aa1!"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  required
                  minLength={8}
                  disabled={isLoading}
                  className="h-11"
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="confirm_password">Bekräfta lösenord</Label>
                <Input
                  id="confirm_password"
                  type="password"
                  autoComplete="new-password"
                  placeholder="Upprepa lösenordet"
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
                {isLoading ? "Sparar..." : "Spara lösenord"}
              </Button>
            </form>
          )}
        </div>
      </div>
    </div>
  );
}
