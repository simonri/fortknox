import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/support/submit-feedback.ts (workspace.api.01): the delivery of a support message
 * (PostHog ticket, else mail through /api/support/contact), which SupportLink (web_shell.web.03) calls on send.
 * Neither channel is ported yet, so the stub reports what Accounted reported when both failed: not delivered, no
 * channel, and no error text (the dialog then shows its own "Kunde inte skicka / Försök igen." toast). A throw would
 * leave the dialog stuck in its sending state. The workspace module replaces this file with the port and closes its
 * row in stubs/web_shell.csv.
 */

export interface SubmitFeedbackInput {
  message: string;
  subject?: string;
  /** Screenshots or PDFs. A message with files goes by email only: the
   *  conversation API carries text, and the desk turns the mail into a
   *  ticket with the files attached. */
  files?: File[];
  /** Force a separate ticket instead of continuing the SDK's current one.
   *  Without it the SDK appends the message to its current ticket, whatever
   *  its status: a resolved one included, which nobody reads. */
  newTicket?: boolean;
}

export type SupportChannel = "email" | "ticket";

export interface SubmitFeedbackResult {
  ok: boolean;
  channels: SupportChannel[];
  error?: string;
  /** Mail delivery only: the address the answer goes to (the mail's Reply-To,
   *  the signed-in user's own), when the server reported it. */
  replyTo?: string;
}

export async function submitFeedback(
  _input: SubmitFeedbackInput,
): Promise<SubmitFeedbackResult> {
  markPortStub("src/lib/support/submit-feedback.ts:submitFeedback");
  return { ok: false, channels: [] };
}
