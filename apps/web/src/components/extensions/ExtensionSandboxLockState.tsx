"use client";

import { Button } from "@fortknox/ui/components/button";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { useRouter } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslations } from "use-intl";
import { EmptyState } from "@/components/ui/empty-state";
import { signOut } from "@/lib/auth/sign-out";
import { resolveIcon } from "@/lib/extensions/icon-resolver";

interface ExtensionSandboxLockStateProps {
  iconName?: string;
  title: string;
  /** One line on what the workspace actually does, so a locked page still explains itself. */
  description: string;
  /** Why it is locked here and what unlocks it. */
  note: string;
  ctaLabel: string;
}

/**
 * Sandbox lock for an extension workspace whose value is an external service
 * (invoice-inbox: AI field extraction plus the forwarding mail address). The
 * sandbox blocks those services outright (lib/sandbox/guard.ts), so an
 * unlocked workspace looks functional and then quietly does nothing.
 *
 * Deliberately not ExtensionUpsellState: an anonymous demo user has no billing
 * to upgrade, they need an account. The CTA signs the anonymous session out
 * first, mirroring SandboxBanner: /register on top of a live anonymous session
 * registers into the sandbox instead of leaving it.
 *
 * Every prop stays a plain string and the icon is resolved here from its name,
 * as in Accounted (where a resolved component could not cross the RSC boundary).
 */
export function ExtensionSandboxLockState({
  iconName,
  title,
  description,
  note,
  ctaLabel,
}: ExtensionSandboxLockStateProps) {
  const [isLeaving, setIsLeaving] = useState(false);
  const router = useRouter();
  const t = useTranslations("extensions");
  const { toast } = useToast();

  async function handleCreateAccount() {
    setIsLeaving(true);
    const { error } = await signOut();
    if (error) {
      // Navigating anyway would land on /register with the anonymous session
      // still live, which registers INTO the sandbox: the exact outcome the
      // sign-out exists to prevent. Stay put and let the user retry.
      toast({
        title: t("sandbox_locked_signout_error_title"),
        description: t("sandbox_locked_signout_error_description"),
        variant: "destructive",
      });
      setIsLeaving(false);
      return;
    }
    router.history.push("/register");
  }

  const Icon = iconName ? resolveIcon(iconName) : undefined;

  return (
    <EmptyState icon={Icon} title={title} description={description}>
      <div className="flex flex-col items-center gap-4">
        <p className="max-w-sm text-sm text-muted-foreground text-balance">
          {note}
        </p>
        <Button onClick={handleCreateAccount} disabled={isLeaving}>
          {ctaLabel}
        </Button>
      </div>
    </EmptyState>
  );
}
