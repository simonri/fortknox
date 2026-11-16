import { PortStub } from "@/lib/port-stub";
import type { InboxChannelContext } from "@/types";

/**
 * Stub of Accounted's src/lib/documents/channel-context-notes.ts renderChannelContextNotes (documents.api.01), which
 * prefills the notes of the Bokför direkt dialog (BookDirectlyDialog, integrations_core.web.03).
 */
export interface ChannelContextNotesOptions {
  includeCaption?: boolean;
}

export function renderChannelContextNotes(
  _ctx: InboxChannelContext | null | undefined,
  _options: ChannelContextNotesOptions = {},
): string | null {
  throw new PortStub(
    "src/lib/documents/channel-context-notes.ts:renderChannelContextNotes",
  );
}

/** renderChannelParticipant, for the WhatsApp block of the invoice inbox's rail (InvoiceInboxWorkspace,
 *  integrations_core.web.04). */
export function renderChannelParticipant(_p: {
  name: string;
  company: string | null;
}): string {
  throw new PortStub(
    "src/lib/documents/channel-context-notes.ts:renderChannelParticipant",
  );
}
