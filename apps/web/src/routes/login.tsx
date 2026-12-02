import { Button } from "@fortknox/ui/components/button";
import { Input } from "@fortknox/ui/components/input";
import { Label } from "@fortknox/ui/components/label";
import { createFileRoute, useNavigate } from "@tanstack/react-router";
import {
  ArrowLeft,
  CircleAlert,
  ExternalLink,
  KeyRound,
  Mail,
} from "lucide-react";
import { lazy, Suspense, useEffect, useRef, useState } from "react";
import { useLocale, useTranslations } from "use-intl";
import { AuthFormError } from "@/components/auth/AuthFormError";
import { AuthPageSkeleton } from "@/components/auth/AuthPageSkeleton";
import type { BankIdResult } from "@/components/auth/BankIdAuth";
import { Link } from "@/components/auth/HrefLink";
import {
  TurnstileChallenge,
  type TurnstileChallengeHandle,
} from "@/components/auth/TurnstileChallenge";
import { isBankIdReturn } from "@/components/bankid/autostart";
import { BrandWordmark } from "@/components/branding/BrandWordmark";
import { SourceCodeFooter } from "@/components/branding/SourceCodeFooter";
import { AttnLine } from "@/components/ui/attn-line";
import { resetAnalyticsIdentity } from "@/lib/analytics/reset";
import { apiUrl } from "@/lib/api-base-url";
import { AUTH_SETTINGS, TERMS_URL } from "@/lib/auth/auth-settings";
import { isBankIdEnabled } from "@/lib/auth/bankid-flags";
import {
  type AuthErrorKind,
  classifyAuthError,
} from "@/lib/auth/classify-auth-error";
import { takeLoginEmailHandoff } from "@/lib/auth/login-email-handoff";
import {
  isLoginMethod,
  LOGIN_METHOD_COOKIE,
  LOGIN_METHOD_PARAM,
  type LoginMethod,
  loginMethodFromParam,
  resolveInitialLoginMethod,
} from "@/lib/auth/login-method";
import { safeReturnTo } from "@/lib/auth/safe-return-to";
import {
  SESSION_ENDED_REASON,
  type SessionTimeoutReason,
  SIGN_OUT_EVERYWHERE_UNCONFIRMED_REASON,
} from "@/lib/auth/session-timeout-shared";
import {
  keepsSignedInVisitorOnLogin,
  leaveAuthPageSignedIn,
} from "@/lib/auth/signed-in-redirect";
import {
  captchaTokenOptions,
  isTurnstileSubmissionBlocked,
} from "@/lib/auth/turnstile";
import { detectWebmailHint } from "@/lib/auth/webmail-search";
import { useBranding } from "@/lib/branding/brand-context";
import {
  type ErrorLocale,
  getErrorMessage,
} from "@/lib/errors/get-error-message";
import { useSearchParams } from "@/lib/navigation/use-search-params";
import { useAuth } from "@/providers/auth";

/*
 * Accounted's src/app/(auth)/login/page.tsx (the method-hint cookie, read here from document.cookie) and
 * login-client.tsx. (auth)/loading.tsx is the route's pendingComponent.
 *
 * Auth0 Universal Login takes the password (PLAN 4.4, DECISIONS 2026-11-16 auth.web.01): the email method keeps the
 * panel and hands the address to Universal Login as login_hint, and everything Accounted did after
 * signInWithPassword (the auth-method hints, the MFA step-up, the pending invite, `next`, the WL-14 landing) runs on
 * the way back through /auth/callback. The password reset request stays the API's (POST /auth/password-reset, with
 * Turnstile). The external providers and SAML are Universal Login's connections, so the panel has none of its own.
 */

const BankIdAuth = lazy(() =>
  import("@/components/auth/BankIdAuth").then((module) => ({
    default: module.BankIdAuth,
  })),
);

export const Route = createFileRoute("/login")({
  component: LoginPage,
  pendingComponent: AuthPageSkeleton,
});

function readLoginMethodCookie(): string | undefined {
  if (typeof document === "undefined") return undefined;
  const match = document.cookie
    .split("; ")
    .find((part) => part.startsWith(`${LOGIN_METHOD_COOKIE}=`));
  return match?.slice(LOGIN_METHOD_COOKIE.length + 1);
}

function LoginPage() {
  const stored = readLoginMethodCookie();
  return <LoginClient initialMethod={isLoginMethod(stored) ? stored : null} />;
}

/**
 * The login panel shows one method at a time (the pattern Swedish users know
 * from banks, Kivra and Fortnox): a primary zone owned by the active method,
 * and the remaining methods as quiet half-width chips under a single divider.
 * `initialMethod` comes from the method-hint cookie, so a returning password
 * user lands straight on the form.
 */
function LoginClient({ initialMethod }: { initialMethod: LoginMethod | null }) {
  const { passwordLoginEnabled, registrationEnabled } = AUTH_SETTINGS;
  const [email, setEmail] = useState("");
  const [isLoading, setIsLoading] = useState(false);
  const [isEmailSent, setIsEmailSent] = useState(false);
  const [showResetPassword, setShowResetPassword] = useState(false);
  const [resetCooldownUntil, setResetCooldownUntil] = useState<number | null>(
    null,
  );
  const [resetCooldownRemaining, setResetCooldownRemaining] = useState(0);
  const [bankIdNoAccount, setBankIdNoAccount] = useState<{
    givenName?: string;
    surname?: string;
  } | null>(null);
  const [bankIdUnavailable, setBankIdUnavailable] = useState(false);
  // Auth failures render inline (see AuthFormError / the field error line),
  // never as a toast: `kind` drives field highlighting and the recovery action.
  const [formError, setFormError] = useState<{
    kind: AuthErrorKind | "bankid" | "oauth";
    message: string;
  } | null>(null);
  const [resetCaptchaToken, setResetCaptchaToken] = useState<string | null>(
    null,
  );
  const emailInputRef = useRef<HTMLInputElement>(null);
  const resetTurnstileRef = useRef<TurnstileChallengeHandle>(null);
  const navigate = useNavigate();
  const auth = useAuth();
  const searchParams = useSearchParams();
  const callbackError = searchParams.get("error");
  const callbackFlow = searchParams.get("flow");
  // Auth0's password-change page returns here with ?success=true after a reset.
  const passwordChanged = searchParams.get("success") === "true";
  const reasonParam = searchParams.get("reason");
  const timeoutReason: SessionTimeoutReason | null =
    reasonParam === "idle" || reasonParam === "absolute" ? reasonParam : null;
  // The proxy found a session in the browser that had ended (signed out on
  // another device, removed, its refresh token refused).
  const sessionEnded = reasonParam === SESSION_ENDED_REASON;
  // "Logga ut från alla enheter" that the auth server did not confirm.
  const everywhereUnconfirmed =
    reasonParam === SIGN_OUT_EVERYWHERE_UNCONFIRMED_REASON;
  // The panel a link asked for: the timeout redirect, or a page that knows
  // which method will work (the signup page's "Logga in" for an address that
  // already has an account opens the e-mail form).
  const requestedMethod = loginMethodFromParam(
    searchParams.get(LOGIN_METHOD_PARAM),
  );
  // Post-login destination, set e.g. by the MCP OAuth authorize endpoint
  // (/login?next=/api/mcp-oauth/authorize?...). Sanitized to a same-origin
  // relative path; '/' means no explicit destination.
  const nextPath = safeReturnTo(searchParams.get("next"), "/");
  // A visitor who arrives here from the MCP consent page and has no account
  // yet must be able to sign up without losing that destination (issue
  // #1814). The register page re-sanitises it through safeReturnTo.
  const registerHref =
    nextPath === "/"
      ? "/register"
      : `/register?next=${encodeURIComponent(nextPath)}`;
  const bankIdEnabled = isBankIdEnabled();
  // Per-request brand merged over getBranding() defaults (WL-12): identical
  // values on default hosts, brand values on branded hosts.
  const branding = useBranding();
  const tAuth = useTranslations("auth");
  const tCommon = useTranslations("common");
  const tReset = useTranslations("reset_password");
  const errorLocale = useLocale() as ErrorLocale;

  // Which method owns the panel: a session-timeout re-login follows the
  // method that timed out; otherwise a requested method, then the cookie
  // hint; a fresh visitor starts on BankID (the Swedish default) when it is
  // enabled. Only the first panel: each method's sign-in is unchanged.
  const [method, setMethod] = useState<LoginMethod>(() =>
    resolveInitialLoginMethod({
      bankIdEnabled,
      passwordLoginEnabled,
      timedOut: timeoutReason !== null,
      requested: requestedMethod,
      remembered: initialMethod,
    }),
  );
  const prevMethodRef = useRef(method);

  // A signed-in visitor has nothing to do here: Accounted's proxy sent them
  // on to `next`, the dashboard otherwise. A timeout re-login and a failed
  // callback stay (keepsSignedInVisitorOnLogin).
  const staysSignedIn = keepsSignedInVisitorOnLogin({
    reason: reasonParam,
    error: callbackError,
  });
  useEffect(() => {
    if (!auth.isLoading && auth.isAuthenticated && !staysSignedIn) {
      leaveAuthPageSignedIn(nextPath, () =>
        navigate({ to: "/", replace: true }),
      );
    }
  }, [auth.isLoading, auth.isAuthenticated, staysSignedIn, navigate, nextPath]);

  // The BankID app came back to a fresh load of this page (Safari reloaded
  // the tab or opened a new one): open the BankID panel, whose mount check
  // offers to continue the identification this browser holds. A panel that
  // opened on e-mail (the last sign-in was a password, or a session timed
  // out) never made that check, and the identification was lost.
  useEffect(() => {
    if (bankIdEnabled && isBankIdReturn(window.location.hash))
      setMethod("bankid");
  }, [bankIdEnabled]);
  // An address the signup page left for this form (it already has an
  // account): filled in, with the caret in the address field. A prefill
  // only, never submitted. It lives in the tab's sessionStorage.
  useEffect(() => {
    const handedOff = takeLoginEmailHandoff();
    if (!handedOff) return;
    setEmail((current) => current || handedOff);
    emailInputRef.current?.focus();
  }, []);
  // An ended session is a sign-out the user did not make here: the previous
  // identity goes, as after a timeout, so a shared device starts clean.
  useEffect(() => {
    if (timeoutReason || sessionEnded) resetAnalyticsIdentity();
  }, [timeoutReason, sessionEnded]);

  // Switching to the email form should land the caret in the first field.
  useEffect(() => {
    if (prevMethodRef.current !== method) {
      prevMethodRef.current = method;
      if (method === "email") emailInputRef.current?.focus();
    }
  }, [method]);

  const switchMethod = (next: LoginMethod) => {
    setFormError(null);
    setMethod(next);
  };

  const openResetForm = () => {
    setFormError(null);
    setResetCaptchaToken(null);
    setShowResetPassword(true);
  };

  const closeResetForm = () => {
    setFormError(null);
    setResetCaptchaToken(null);
    setShowResetPassword(false);
  };

  // Reset cooldown timer
  useEffect(() => {
    if (!resetCooldownUntil) return;
    const tick = () => {
      const remaining = Math.max(
        0,
        Math.ceil((resetCooldownUntil - Date.now()) / 1000),
      );
      setResetCooldownRemaining(remaining);
      if (remaining <= 0) setResetCooldownUntil(null);
    };
    tick();
    const interval = setInterval(tick, 1000);
    return () => clearInterval(interval);
  }, [resetCooldownUntil]);

  const handleBankIdComplete = async (result: BankIdResult) => {
    if (result.error === "no_account") {
      setBankIdNoAccount({
        givenName: result.givenName,
        surname: result.surname,
      });
      setMethod("email");
      return;
    }

    if (result.error === "service_unavailable") {
      setBankIdUnavailable(true);
      setMethod("email");
      return;
    }

    if (result.error === "email_unconfirmed") {
      // The BankID identity exists but its e-mail was never confirmed: the
      // server re-sent the confirmation mail and explains what to do.
      setFormError({
        kind: "bankid",
        message: result.message ?? tAuth("bankid_email_unconfirmed"),
      });
      return;
    }
    if (result.error) {
      setFormError({ kind: "bankid", message: tAuth("login_failed_bankid") });
      return;
    }
    // A completed BankID login (BankIdAuth's tokenHash answer) becomes an Auth0 session through the exchange PLAN 9
    // chooses (FOLLOWUPS auth.web.02); then the rest of the flow runs through /auth/callback like the email method.
  };

  // Universal Login takes the password; the callback finishes the sign-in.
  const handleEmailLogin = async (e: React.FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    setFormError(null);
    setIsLoading(true);

    const formData = new FormData(e.currentTarget);
    const emailValue = (formData.get("email") as string) || email;

    try {
      await auth.login({
        loginHint: emailValue,
        returnTo: `/auth/callback?${new URLSearchParams({ next: nextPath, returnTo: nextPath, method: "password" })}`,
      });
    } catch (error) {
      setFormError({
        kind: "unknown",
        message: getErrorMessage(error, {
          context: "auth",
          locale: errorLocale,
        }),
      });
      setIsLoading(false);
    }
  };

  const handleResetPassword = async (e: React.FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    setFormError(null);

    if (isTurnstileSubmissionBlocked(resetCaptchaToken)) {
      setFormError({ kind: "unknown", message: tAuth("turnstile_required") });
      return;
    }

    setIsLoading(true);

    const formData = new FormData(e.currentTarget);
    const emailValue = (formData.get("email") as string) || email;

    try {
      // Server-side reset (POST /auth/password-reset): the route resolves
      // the recovery callback against the brands table from the request
      // host, so the browser carries no domain list and a new brand needs no
      // redeploy. Captcha and rate limits are the route's.
      const res = await fetch(apiUrl("/auth/password-reset"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          email: emailValue,
          captchaToken:
            captchaTokenOptions(resetCaptchaToken).captchaToken ?? null,
        }),
      });

      if (!res.ok) {
        const json = await res.json().catch(() => ({}));
        const error = {
          code: json?.error?.code,
          message:
            (errorLocale === "en"
              ? json?.error?.message_en
              : json?.error?.message) ?? json?.error?.message,
          status: res.status,
        };
        const kind = classifyAuthError(error);
        setFormError({
          kind,
          message:
            kind === "rate_limited"
              ? tAuth("login_error_rate_limited")
              : getErrorMessage(error, {
                  context: "auth",
                  locale: errorLocale,
                }),
        });
        return;
      }

      // The full-screen "check your email" confirmation below is the
      // feedback; no toast needed on top of it.
      setEmail(emailValue);
      setResetCooldownUntil(Date.now() + 60_000);
      setIsEmailSent(true);
    } catch (error) {
      setFormError({
        kind: "unknown",
        message: getErrorMessage(error, {
          context: "auth",
          locale: errorLocale,
        }),
      });
    } finally {
      resetTurnstileRef.current?.reset();
      setIsLoading(false);
    }
  };

  // Credential/form failures attach to the form; BankID and Google failures
  // belong to the panel (they originate outside the fields).
  const panelError =
    formError && (formError.kind === "bankid" || formError.kind === "oauth")
      ? formError
      : null;
  const formLevelError = formError && !panelError ? formError : null;

  // Email sent confirmation screen
  if (isEmailSent) {
    const webmailHint = detectWebmailHint(email, branding.authEmailFrom);

    return (
      <div className="min-h-dvh flex flex-col items-center justify-center bg-frame p-4">
        <div className="w-full max-w-sm animate-slide-up space-y-8">
          <div className="flex justify-center">
            <div className="h-14 w-14 rounded-xl bg-primary/8 flex items-center justify-center">
              <Mail className="h-7 w-7 text-primary" />
            </div>
          </div>

          <div className="text-center space-y-2">
            <h1 className="text-2xl tracking-tight">
              {tAuth("email_sent_title")}
            </h1>
            <p className="text-muted-foreground text-sm leading-relaxed">
              {showResetPassword
                ? tAuth.rich("email_sent_body_reset", {
                    email,
                    strong: (chunks) => (
                      <span className="font-medium text-foreground">
                        {chunks}
                      </span>
                    ),
                  })
                : tAuth.rich("email_sent_body_login", {
                    email,
                    strong: (chunks) => (
                      <span className="font-medium text-foreground">
                        {chunks}
                      </span>
                    ),
                  })}
            </p>
          </div>

          <div className="rounded-xl border border-border bg-background p-4">
            <p className="text-sm text-muted-foreground text-center leading-relaxed">
              {showResetPassword
                ? tAuth("email_sent_hint_reset")
                : tAuth("email_sent_hint_login")}
            </p>
          </div>

          <div className="space-y-2">
            {webmailHint && (
              <Button className="w-full" asChild>
                <a
                  href={webmailHint.url}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {tAuth(
                    webmailHint.hasSearch
                      ? "open_webmail_search"
                      : "open_webmail_inbox",
                    {
                      provider: webmailHint.name,
                    },
                  )}
                  <ExternalLink className="ml-2 h-4 w-4" />
                </a>
              </Button>
            )}
            <Button
              variant="ghost"
              className="w-full text-muted-foreground"
              onClick={() => {
                setIsEmailSent(false);
                setShowResetPassword(false);
              }}
            >
              <ArrowLeft className="mr-2 h-4 w-4" />
              {tCommon("back")}
            </Button>
          </div>
        </div>
      </div>
    );
  }

  // Reset password form
  if (showResetPassword) {
    return (
      <div className="min-h-dvh flex flex-col items-center justify-center bg-frame p-4">
        <div className="w-full max-w-sm animate-slide-up">
          <div className="text-center mb-10">
            <div className="flex justify-center mb-4">
              <div className="h-14 w-14 rounded-xl bg-primary/8 flex items-center justify-center">
                <KeyRound className="h-7 w-7 text-primary" />
              </div>
            </div>
            <h1 className="text-2xl tracking-tight">{tAuth("reset_title")}</h1>
            <p className="text-muted-foreground text-sm mt-2">
              {tAuth("reset_subtitle")}
            </p>
          </div>

          <div className="rounded-xl border border-border bg-background p-6">
            <form onSubmit={handleResetPassword} className="space-y-4">
              {formError && <AuthFormError message={formError.message} />}
              <div className="space-y-2">
                <Label htmlFor="email">{tAuth("email_label")}</Label>
                <Input
                  id="email"
                  name="email"
                  type="email"
                  autoComplete="email"
                  placeholder={tAuth("email_placeholder")}
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  required
                  disabled={isLoading}
                  className="h-11"
                />
              </div>
              <TurnstileChallenge
                ref={resetTurnstileRef}
                action="accounted_password_reset"
                onTokenChange={setResetCaptchaToken}
              />
              <Button
                type="submit"
                size="lg"
                className="w-full"
                loading={isLoading}
                disabled={
                  !!resetCooldownUntil ||
                  isTurnstileSubmissionBlocked(resetCaptchaToken)
                }
              >
                {isLoading
                  ? tAuth("reset_sending")
                  : resetCooldownUntil
                    ? tAuth("reset_cooldown", {
                        seconds: resetCooldownRemaining,
                      })
                    : tAuth("reset_button")}
              </Button>
            </form>
          </div>

          <Button
            variant="ghost"
            className="w-full mt-4 text-muted-foreground"
            onClick={closeResetForm}
          >
            <ArrowLeft className="mr-2 h-4 w-4" />
            {tAuth("back_to_login")}
          </Button>
        </div>
      </div>
    );
  }

  const showBankIdChip = method === "email" && bankIdEnabled;
  const showEmailChip = method === "bankid" && passwordLoginEnabled;
  const chipCount = (showBankIdChip ? 1 : 0) + (showEmailChip ? 1 : 0);

  const hasPrimaryMethod =
    (method === "bankid" && bankIdEnabled) ||
    (method === "email" && passwordLoginEnabled);
  const hasSecondaryMethods = chipCount > 0;

  return (
    <div className="min-h-dvh flex flex-col items-center justify-center bg-frame p-4">
      <div className="w-full max-w-sm animate-slide-up">
        <header className="text-center mb-8">
          <h1 className="sr-only">{tAuth("login_title")}</h1>
          <BrandWordmark size="hero" />
        </header>

        <div className="rounded-xl border border-border bg-background p-6">
          {timeoutReason && (
            <div role="alert" className="mb-4">
              <AttnLine>
                {timeoutReason === "idle"
                  ? tAuth("session_idle")
                  : tAuth("session_absolute")}
              </AttnLine>
            </div>
          )}
          {sessionEnded && (
            <div role="alert" className="mb-4">
              <AttnLine>{tAuth("session_ended")}</AttnLine>
            </div>
          )}
          {everywhereUnconfirmed && (
            <div role="alert" className="mb-4">
              <AttnLine>{tAuth("sign_out_everywhere_unconfirmed")}</AttnLine>
            </div>
          )}
          {passwordChanged && (
            <div role="status" className="mb-4">
              <AttnLine>
                {`${tReset("saved_title")}. ${tReset("saved_description")}`}
              </AttnLine>
            </div>
          )}
          {(callbackError === "auth_error" || auth.error) && (
            <div className="mb-4">
              {callbackFlow === "oauth" || (auth.error && !callbackError) ? (
                <AuthFormError
                  message={`${tAuth("callback_error_title_oauth")}. ${tAuth("callback_error_body_oauth")}`}
                />
              ) : callbackFlow === "recovery" ? (
                <AuthFormError
                  message={`${tAuth("callback_error_title")}. ${tAuth("callback_error_body")}`}
                  action={
                    <button
                      type="button"
                      onClick={openResetForm}
                      className="font-medium underline underline-offset-2"
                    >
                      {tAuth("request_new_reset_link")}
                    </button>
                  }
                />
              ) : (
                <AuthFormError
                  message={`${tAuth("callback_error_title_signup")}. ${tAuth("callback_error_body_signup")}`}
                />
              )}
            </div>
          )}
          {panelError && (
            <div className="mb-4">
              <AuthFormError message={panelError.message} />
            </div>
          )}
          {bankIdNoAccount && (
            <div className="mb-4 text-[13px] leading-5">
              <p className="font-medium">
                {tAuth("bankid_no_account_greeting", {
                  name: bankIdNoAccount.givenName ?? "",
                })}
              </p>
              <p className="mt-1 text-muted-foreground">
                {tAuth("bankid_no_account_body")}
              </p>
              {passwordLoginEnabled && registrationEnabled && (
                <p className="mt-1">
                  <Link
                    href={registerHref}
                    className="text-muted-foreground underline underline-offset-2 hover:text-foreground transition-colors"
                  >
                    {tAuth("bankid_no_account_create")}
                  </Link>
                </p>
              )}
            </div>
          )}
          {bankIdUnavailable && (
            <div className="mb-4 text-[13px] leading-5">
              <p className="font-medium">{tAuth("bankid_unavailable_title")}</p>
              <p className="mt-1 text-muted-foreground">
                {tAuth("bankid_unavailable_body")}
              </p>
            </div>
          )}

          <div key={method} className="animate-fade-in">
            {method === "bankid" && bankIdEnabled ? (
              <Suspense fallback={null}>
                <BankIdAuth
                  mode="login"
                  hero
                  onComplete={handleBankIdComplete}
                />
              </Suspense>
            ) : method === "email" && passwordLoginEnabled ? (
              <form onSubmit={handleEmailLogin} className="space-y-4">
                <div className="space-y-2">
                  <div className="flex items-center justify-between">
                    <Label htmlFor="email">{tAuth("email_label")}</Label>
                    <button
                      type="button"
                      onClick={openResetForm}
                      className="text-xs text-muted-foreground hover:text-foreground transition-colors underline underline-offset-2"
                    >
                      {tAuth("forgot_password")}
                    </button>
                  </div>
                  <Input
                    ref={emailInputRef}
                    id="email"
                    name="email"
                    type="email"
                    autoComplete="email"
                    placeholder={tAuth("email_placeholder")}
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                    required
                    disabled={isLoading}
                    className="h-11"
                  />
                  {formLevelError && (
                    <p
                      role="alert"
                      className="animate-fade-in flex items-start gap-2 pt-1 text-[13px] leading-5 text-destructive"
                    >
                      <CircleAlert
                        className="mt-0.5 h-3.5 w-3.5 shrink-0"
                        aria-hidden="true"
                      />
                      <span>{formLevelError.message}</span>
                    </p>
                  )}
                </div>
                <Button
                  type="submit"
                  size="lg"
                  className="w-full"
                  loading={isLoading}
                >
                  {isLoading ? tAuth("logging_in") : tAuth("login_button")}
                </Button>
              </form>
            ) : (
              <p className="text-center text-sm text-muted-foreground">
                {tAuth("no_login_methods")}
              </p>
            )}
          </div>

          {hasPrimaryMethod && hasSecondaryMethods && (
            <>
              <div className="relative my-6">
                <div className="absolute inset-0 flex items-center">
                  <div className="w-full border-t border-border" />
                </div>
                <div className="relative flex justify-center">
                  <span className="bg-background px-3 text-xs text-muted-foreground">
                    {tAuth("or_divider")}
                  </span>
                </div>
              </div>
              <div
                className={
                  chipCount === 2
                    ? "grid grid-cols-2 gap-3"
                    : "grid grid-cols-1 gap-3"
                }
              >
                {showBankIdChip && (
                  <Button
                    type="button"
                    variant="outline"
                    className="w-full gap-2"
                    onClick={() => switchMethod("bankid")}
                  >
                    <img
                      src="/logos/bankid-seeklogo.svg"
                      alt=""
                      width={18}
                      height={18}
                      className="dark:invert"
                    />
                    BankID
                  </Button>
                )}
                {showEmailChip && (
                  <Button
                    type="button"
                    variant="outline"
                    className="w-full gap-2"
                    onClick={() => switchMethod("email")}
                  >
                    <Mail
                      className="h-4 w-4 text-muted-foreground"
                      aria-hidden="true"
                    />
                    {tAuth("method_email_chip")}
                  </Button>
                )}
              </div>
            </>
          )}
        </div>

        {passwordLoginEnabled && registrationEnabled && (
          <p className="mt-6 text-center text-[13px] text-muted-foreground">
            {tAuth("login_new_here")}{" "}
            <Link
              href={registerHref}
              className="font-medium text-foreground underline underline-offset-2 hover:opacity-80 transition-opacity"
            >
              {tAuth("no_account")}
            </Link>
          </p>
        )}

        <p className="mt-3 text-center text-xs text-muted-foreground/80 leading-relaxed">
          {tAuth("terms_prefix")}{" "}
          {/* The platform's terms live on the marketing site; the privacy
              policy is the in-app /privacy page (host-relative, so it works
              on branded byrå domains too). New tab: don't lose login state. */}
          <a
            href={TERMS_URL}
            target="_blank"
            rel="noopener noreferrer"
            className="underline underline-offset-2 hover:text-foreground transition-colors"
          >
            {tAuth("terms_link")}
          </a>{" "}
          {tAuth("terms_and")}{" "}
          <a
            href="/privacy"
            target="_blank"
            rel="noopener noreferrer"
            className="underline underline-offset-2 hover:text-foreground transition-colors"
          >
            {tAuth("privacy_link")}
          </a>
          .
        </p>

        {/* AGPL section 13 source offer (WL-06): renders on both default and
            branded hosts; never gate this on a brand. */}
        <SourceCodeFooter className="mt-4" />
      </div>
    </div>
  );
}
