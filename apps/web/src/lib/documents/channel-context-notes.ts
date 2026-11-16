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
