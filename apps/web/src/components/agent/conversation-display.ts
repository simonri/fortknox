/**
 * The row type of Accounted's src/components/agent/conversation-display.ts, which GET /agent/conversations lists and
 * the chat layout hands the sidebar. The rest of the file (labels, date buckets) comes with agent.web.03.
 */
export interface ConversationRow {
  id: string;
  intent_id: string;
  context_ref: string | null;
  title: string | null;
  pinned: boolean;
  archived: boolean;
  last_message_at: string | null;
  last_message_preview: string | null;
  created_at: string;
}
