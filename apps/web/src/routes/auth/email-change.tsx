import { Button } from "@fortknox/ui/components/button";
import { createFileRoute } from "@tanstack/react-router";
import { MailCheck, Mails, MailWarning } from "lucide-react";
import { useEffect, useState } from "react";
import { AuthPageSkeleton } from "@/components/auth/AuthPageSkeleton";
import { Link } from "@/components/auth/HrefLink";
import { resolvePostLoginDestination } from "@/lib/company/post-login-landing";
import { useSearchParams } from "@/lib/navigation/use-search-params";
import { useAuth } from "@/providers/auth";

/**
 * Landing page for email-change confirmation clicks (/auth/callback redirects
 * here for type=email_change). Swedish-only like the other (auth) surfaces:
 * the reader may not even have a session, so user-preference locale does not
 * apply.
 *
 * Secure email change requires a click in BOTH mails (new address + current
 * address), and this page is the only feedback the user gets after each
 * click, so it must say exactly what remains.
 *
 * Accounted's server component resolved the 'done' CTA with landing-server.ts for a signed-in reader; the browser
 * asks the same landing (post-login-landing.ts, GET /clients/landing) once the session is known.
 */

type EmailChangeStatus = "partial" | "done" | "failed";

const CONTENT: Record<
  EmailChangeStatus,
  { heading: string; body: string; cta: string; href: string }
> = {
  partial: {
    heading: "Ett klick kvar",
    body: "Din bekräftelse är registrerad. Av säkerhetsskäl skickades två mail, ett till din nya adress och ett till din nuvarande. Öppna det andra mailet och klicka på länken där för att slutföra bytet.",
    cta: "Gå till startsidan",
    href: "/",
  },
  done: {
    heading: "E-postadressen är ändrad",
    body: "Klart! Din nya e-postadress gäller nu när du loggar in med e-post. Loggar du in med Google fortsätter det att fungera som vanligt.",
    cta: "Gå till startsidan",
    href: "/",
  },
  failed: {
    heading: "Länken är ogiltig eller har gått ut",
    body: "Bekräftelselänken kunde inte användas. Begär bytet igen under Inställningar → Du → Ditt konto, så skickas två nya bekräftelsemail direkt.",
    cta: "Gå till kontoinställningar",
    href: "/settings/account",
  },
};

function isEmailChangeStatus(
  value: string | null | undefined,
): value is EmailChangeStatus {
  return value === "partial" || value === "done" || value === "failed";
}

export const Route = createFileRoute("/auth/email-change")({
  component: EmailChangeStatusPage,
  pendingComponent: AuthPageSkeleton,
});

function EmailChangeStatusPage() {
  const status = useSearchParams().get("status");
  const resolved: EmailChangeStatus = isEmailChangeStatus(status)
    ? status
    : "failed";
  const content = CONTENT[resolved];
  const { isLoading, isAuthenticated } = useAuth();

  // On completion the CTA goes where the callback would have sent the user
  // before this page existed (WL-14: byrå staff on their home domain land in
  // the cockpit, everyone else on the dashboard). Any failure degrades to '/'.
  const [href, setHref] = useState(content.href);
  useEffect(() => {
    setHref(content.href);
    if (resolved !== "done" || isLoading || !isAuthenticated) return;
    let cancelled = false;
    resolvePostLoginDestination()
      .then((destination) => {
        if (!cancelled) setHref(destination);
      })
      .catch(() => {
        if (!cancelled) setHref(content.href);
      });
    return () => {
      cancelled = true;
    };
  }, [resolved, content.href, isLoading, isAuthenticated]);

  const Icon =
    resolved === "done"
      ? MailCheck
      : resolved === "partial"
        ? Mails
        : MailWarning;

  return (
    <div className="min-h-dvh flex flex-col items-center justify-center bg-background p-4">
      <div className="w-full max-w-sm animate-slide-up text-center">
        <div className="flex justify-center mb-4">
          <div className="h-14 w-14 rounded-lg bg-secondary flex items-center justify-center">
            <Icon className="h-7 w-7 text-primary" />
          </div>
        </div>
        <h1 className="font-display text-3xl tracking-tight">
          {content.heading}
        </h1>
        <p className="text-muted-foreground text-sm mt-2">{content.body}</p>
        <Button asChild size="lg" className="mt-8">
          <Link href={href}>{content.cta}</Link>
        </Button>
      </div>
    </div>
  );
}
