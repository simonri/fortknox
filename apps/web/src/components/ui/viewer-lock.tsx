import { useTranslations } from "use-intl";
import { useCanWrite } from "@/lib/hooks/use-can-write";

/**
 * Stub of Accounted's src/components/ui/viewer-lock.tsx (web_shell.web.06) holding useViewerLock with its TS body,
 * for MailConnectionsPanel. web_shell ports the file (with ViewerLock and useViewerRedirect) over this one.
 *
 * The one lock for a read-only member (role viewer, use-can-write.ts).
 * A write control takes `disabled={!canWrite || ...}` and `title={lockedTitle}`;
 * `lockedTitle` is undefined for a writer, so a writer's button is untouched.
 * The server refuses the write either way (requireWrite): this only keeps a
 * viewer from being offered what they cannot do.
 */
export function useViewerLock(): {
  canWrite: boolean;
  lockedTitle: string | undefined;
} {
  const { canWrite } = useCanWrite();
  const t = useTranslations("common");
  return {
    canWrite,
    lockedTitle: canWrite ? undefined : t("viewer_disabled_tooltip"),
  };
}
