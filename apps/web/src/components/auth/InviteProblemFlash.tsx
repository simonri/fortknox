import { toast } from "@fortknox/ui/hooks/use-toast";
import { useEffect } from "react";
import { useTranslations } from "use-intl";
import { INVITE_PROBLEM_MESSAGE_KEYS } from "@/lib/auth/consume-invite-cookie";
import { takeInviteProblem } from "@/lib/auth/invite-problem-flash";

/**
 * Shows the invite toast the /auth/callback page kept for this page load (lib/auth/invite-problem-flash): the toast
 * Accounted's login and MFA verify pages showed after acceptPendingInvite, with the same title, body and variant.
 */
export function InviteProblemFlash() {
  const tInvite = useTranslations("invite");

  useEffect(() => {
    const problem = takeInviteProblem();
    if (!problem) return;
    const keys = INVITE_PROBLEM_MESSAGE_KEYS[problem];
    toast({
      title: tInvite(keys.title),
      description: tInvite(keys.body),
      variant: "destructive",
    });
  }, [tInvite]);

  return null;
}
