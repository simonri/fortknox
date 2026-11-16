import type { ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";
import { cn } from "@/lib/utils";

/** The platform support address (api.companies.branding_config's default support_email). */
export const SUPPORT_EMAIL = "support@fortknox.example";

/**
 * Stand-in for Accounted's src/components/ui/support-link.tsx (web_shell.web.03), which the error pages
 * (web_shell.web.01) render. The real one is the support dialog over PostHog Support conversations with a mail
 * fallback, built on workspace's src/lib/support/* and documents' image shrinking, none of which is ported yet. Until
 * web.03 ports it, the trigger opens the mail fallback directly, the same mailto link global-error.tsx renders.
 */
export function SupportLink({
  variant = "inline",
  subject,
  children,
  className,
}: {
  variant?: "inline" | "muted" | "hidden";
  subject?: string;
  children?: ReactNode;
  className?: string;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
}) {
  markPortStub("src/components/ui/support-link.tsx:SupportLink");
  if (variant === "hidden") return null;
  const href = `mailto:${SUPPORT_EMAIL}${subject ? `?subject=${encodeURIComponent(subject)}` : ""}`;
  return (
    <a
      href={href}
      className={cn(
        variant === "inline"
          ? "underline underline-offset-4 hover:text-foreground"
          : "text-muted-foreground hover:text-foreground",
        className,
      )}
    >
      {children ?? "Kontakta support"}
    </a>
  );
}
