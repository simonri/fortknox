import { Button } from "@fortknox/ui/components/button";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { createFileRoute, useRouter } from "@tanstack/react-router";
import { LogOut, ShieldCheck } from "lucide-react";
import { useEffect, useState } from "react";
import { useTranslations } from "use-intl";
import { AuthPageSkeleton } from "@/components/auth/AuthPageSkeleton";
import { SupportLink } from "@/components/ui/support-link";
import {
  callbackReturnPath,
  MFA_STEP_UP_ACR,
  MFA_VERIFY_RETURN,
} from "@/lib/auth/auth-settings";
import { safeReturnTo } from "@/lib/auth/safe-return-to";
import { readSessionClaims } from "@/lib/auth/session-claims";
import { useSearchParams } from "@/lib/navigation/use-search-params";
import { useAuth } from "@/providers/auth";

/*
 * Accounted's src/app/(auth)/mfa/verify/page.tsx; (auth)/loading.tsx is the route's pendingComponent.
 *
 * Auth0 MFA takes the code (PLAN 4.4, DECISIONS 2026-11-16 auth.web.01): the button asks Universal Login for an MFA
 * step-up, which challenges the enrolled factor and counts the wrong codes and lockouts itself. What Accounted did
 * after a verified code (the pending invite, `returnTo`, the WL-14 landing, always a hard navigation) runs on the way
 * back through /auth/callback, which carries `returnTo`.
 */

export const Route = createFileRoute("/mfa/verify")({
  component: MfaVerifyContent,
  pendingComponent: AuthPageSkeleton,
});

function MfaVerifyContent() {
  const t = useTranslations("mfa");
  const tCommon = useTranslations("common");
  const [isLoading, setIsLoading] = useState(false);
  const { toast } = useToast();
  const router = useRouter();
  const searchParams = useSearchParams();
  const auth = useAuth();

  // Step-up landing target. Set by callers that need AAL2 to do something
  // sensitive (set/change password, unenroll MFA, etc.): /account/password
  // and SecuritySettings redirect here when the API rejects with "AAL2 session
  // is required". Falls back to the dashboard for direct visits.
  const returnTo = safeReturnTo(searchParams.get("returnTo"), "/");

  // No verified factor: nothing to verify (the token's has_verified_factor;
  // a token that does not say leaves the page to Auth0).
  useEffect(() => {
    if (auth.isLoading || !auth.isAuthenticated) return;
    let cancelled = false;
    void readSessionClaims(auth.getAccessToken).then((claims) => {
      if (!cancelled && claims?.hasVerifiedFactor === false) {
        router.history.push("/");
      }
    });
    return () => {
      cancelled = true;
    };
  }, [auth.isLoading, auth.isAuthenticated, auth.getAccessToken, router]);

  const handleVerify = async (e: React.FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    setIsLoading(true);

    try {
      await auth.login({
        acrValues: MFA_STEP_UP_ACR,
        returnTo: callbackReturnPath(returnTo, MFA_VERIFY_RETURN),
      });
    } catch {
      toast({
        title: t("verify_failed_title"),
        description: t("unexpected_error"),
        variant: "destructive",
      });
      setIsLoading(false);
    }
  };

  const handleLogout = () => {
    auth.logout();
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
          <h1 className="text-2xl tracking-tight">{t("verify_title")}</h1>
          <p className="text-muted-foreground text-sm mt-2">
            {t("verify_subtitle_full")}
          </p>
        </div>

        <div className="rounded-lg border bg-card p-6">
          <form onSubmit={handleVerify} className="space-y-5">
            <Button
              type="submit"
              size="lg"
              className="w-full"
              loading={isLoading}
            >
              {isLoading ? t("verifying") : t("verify_button")}
            </Button>
          </form>
        </div>

        <Button
          variant="ghost"
          className="w-full mt-4 text-muted-foreground"
          onClick={handleLogout}
        >
          <LogOut className="mr-2 h-4 w-4" />
          {tCommon("logout")}
        </Button>

        <p className="text-xs text-muted-foreground text-center mt-4">
          {t("lost_authenticator")}{" "}
          <SupportLink
            variant="muted"
            subject="MFA: cannot sign in"
            className="inline"
          >
            {t("contact_support")}
          </SupportLink>
        </p>
      </div>
    </div>
  );
}
