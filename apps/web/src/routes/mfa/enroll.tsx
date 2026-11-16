import { Button } from "@fortknox/ui/components/button";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { createFileRoute, useRouter } from "@tanstack/react-router";
import { ArrowLeft, ShieldCheck } from "lucide-react";
import { useEffect, useState } from "react";
import { AuthPageSkeleton } from "@/components/auth/AuthPageSkeleton";
import {
  callbackReturnPath,
  MFA_ENROLL_PARAM,
  MFA_STEP_UP_ACR,
} from "@/lib/auth/auth-settings";
import { userHasPassword } from "@/lib/auth/has-password";
import { safeReturnTo } from "@/lib/auth/safe-return-to";
import { readSessionClaims } from "@/lib/auth/session-claims";
import { useSearchParams } from "@/lib/navigation/use-search-params";
import { useAuth } from "@/providers/auth";

/*
 * Accounted's src/app/(auth)/mfa/enroll/page.tsx; (auth)/loading.tsx is the route's pendingComponent.
 *
 * Auth0 MFA enrols the factor (PLAN 4.4, DECISIONS 2026-11-16 auth.web.01): the first screen stays, and "Fortsätt"
 * sends the user to Universal Login with the enrolment parameter, where the post-login Action enrols a TOTP factor
 * (the QR code, the manual key and the first code are Auth0's screens) and the session comes back at AAL2. The way
 * back runs through /auth/callback to `returnTo`, always a hard navigation, as Accounted's leave() was.
 */

export const Route = createFileRoute("/mfa/enroll")({
  component: MfaEnrollContent,
  pendingComponent: AuthPageSkeleton,
});

function MfaEnrollContent() {
  const [isEnrolling, setIsEnrolling] = useState(false);
  const { toast } = useToast();
  const router = useRouter();
  const searchParams = useSearchParams();
  const auth = useAuth();

  const returnTo = safeReturnTo(searchParams.get("returnTo"), "/");

  // Back must not bounce into the consent page: with no factor enrolled it
  // redirects straight back here. Abort the connect flow to the app instead.
  const abort = () => {
    router.history.push(returnTo.startsWith("/api/") ? "/" : returnTo);
  };

  // UX defense: the session gate already blocks this route for BankID-only
  // users without a password, but a stale tab might land here too. Bounce
  // them to the set-password flow before they enroll a factor they cannot
  // later un-enroll without AAL2.
  useEffect(() => {
    if (auth.isLoading || !auth.isAuthenticated) return;
    let cancelled = false;
    (async () => {
      const claims = await readSessionClaims(auth.getAccessToken);
      if (cancelled || !claims) return;
      if (!userHasPassword(claims)) {
        router.history.replace(
          `/account/set-password?returnTo=${encodeURIComponent(
            `/mfa/enroll?returnTo=${encodeURIComponent(returnTo)}`,
          )}`,
        );
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [auth.isLoading, auth.isAuthenticated]);

  const handleEnroll = async () => {
    setIsEnrolling(true);

    try {
      await auth.login({
        acrValues: MFA_STEP_UP_ACR,
        params: { [MFA_ENROLL_PARAM]: "enroll" },
        returnTo: callbackReturnPath(returnTo),
      });
    } catch {
      toast({
        title: "Kunde inte aktivera 2FA",
        description: "Ett oväntat fel uppstod.",
        variant: "destructive",
      });
      setIsEnrolling(false);
    }
  };

  return (
    <div className="min-h-dvh flex flex-col items-center justify-center bg-frame p-4">
      <div className="w-full max-w-sm animate-slide-up">
        <div className="text-center mb-10">
          <div className="flex justify-center mb-4">
            <div className="h-14 w-14 rounded-xl bg-primary/8 flex items-center justify-center">
              <ShieldCheck className="h-7 w-7 text-primary" />
            </div>
          </div>
          <h1 className="text-2xl tracking-tight">
            Aktivera tvåfaktorsautentisering
          </h1>
          <p className="text-muted-foreground text-sm mt-2">
            Skydda ditt konto med en autentiseringsapp som Google Authenticator
            eller Authy
          </p>
        </div>

        <div className="rounded-lg border bg-card p-6">
          <div className="space-y-4">
            <div className="rounded-lg border bg-muted/50 p-4">
              <p className="text-sm text-muted-foreground leading-relaxed">
                Du behöver en autentiseringsapp på din telefon. Appen genererar
                en tidsbegränsad kod som du anger vid varje inloggning.
              </p>
            </div>
            <Button
              size="lg"
              className="w-full"
              onClick={handleEnroll}
              loading={isEnrolling}
            >
              {isEnrolling ? "Förbereder..." : "Fortsätt"}
            </Button>
          </div>
        </div>

        <Button
          variant="ghost"
          className="w-full mt-4 text-muted-foreground"
          onClick={abort}
        >
          <ArrowLeft className="mr-2 h-4 w-4" />
          Tillbaka
        </Button>
      </div>
    </div>
  );
}
