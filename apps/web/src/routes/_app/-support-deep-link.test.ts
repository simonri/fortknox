/*
 * Port of Accounted's src/app/(dashboard)/__tests__/support-deep-link.test.ts (web_shell.delta.01). The suite reads its
 * subjects at their Fortknox places (./-source-pins.ts) and waits, skipped, while one of them is not at the
 * f55bc8614 pin: WAITING names each with the chunk that brings it there, and the suite runs once that chunk closes.
 *
 * Its first describe ("the ?support=1 deep link": the host in every dashboard shell, the company one included) is
 * rendered in components/shell/DashboardShell.test.tsx, where the shells are.
 */
/**
 * crm#1393: the "we have answered, log in" mail links to /?support=1, which
 * SupportDialogHost turns into the open support dialog. The host was mounted
 * only in the no-company shell, so for everyone with a company the link
 * opened nothing and the answer looked gone. Once mounted, the dialog opened
 * with the page, before PostHog Support had loaded, and showed the empty mail
 * form instead of the thread. Components are not rendered in this suite
 * (vitest runs in `node`), so the wiring is pinned on the source; the wait
 * itself is tested in lib/support/__tests__/conversations.test.ts.
 */
import { describe, expect, it } from "vitest";
import { subjectSource, waitingFor } from "./-source-pins";

const WAITING = waitingFor({
  "components/ui/support-link.tsx": "web_shell.delta.02",
});

const dialog = subjectSource("components/ui/support-link.tsx");

describe.skipIf(WAITING.length > 0)(
  "the support dialog decides only once Support has loaded",
  () => {
    it("bootstrap waits for readiness before falling back to the mail form", () => {
      const body = dialog.slice(
        dialog.indexOf("const bootstrap = useCallback"),
      );
      const waitAt = body.indexOf("await whenConversationsReady()");
      // Fortknox formats with double quotes (web_shell.delta.02).
      const emailAt = body.indexOf('setView("email")');
      expect(waitAt).toBeGreaterThan(-1);
      expect(emailAt).toBeGreaterThan(waitAt);
    });

    it("never asks the SDK once at open", () => {
      expect(dialog).not.toMatch(/conversationsAvailable\(\)/);
    });

    it("the trigger dot asks for tickets after readiness too", () => {
      const effect = dialog.slice(
        dialog.indexOf("// Unread dot on the trigger"),
      );
      expect(effect.indexOf("whenConversationsReady()")).toBeGreaterThan(-1);
      expect(effect.indexOf("whenConversationsReady()")).toBeLessThan(
        effect.indexOf("listTickets()"),
      );
    });
  },
);
